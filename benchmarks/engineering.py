"""临时工程两个相关目标，开发和独立审查均使用真实模型。仅写固定 JSON 数据文件。"""

import asyncio
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace

from app.agent.turn import Turn
from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.builtin.tasks.development import command
from app.plugins.builtin.tasks.task_center import TaskCenter, root_of
from app.plugins.presets.automation import Driver, load
from app.plugins.presets.team_planner import Planner

GOALS = [
    "修复 rates.json 和 counts.json，两个文件均为 JSON 对象，仅包含 apple、pear 两个整数。单价分别为 7、11，数量分别为 3、2。只需修复这两个文件。",
    "在上游单价和数量修复后新增 invoice.json，仅包含 apple、pear 两个商品小计与 total 总计，按单价乘数量计算。所有值为整数。",
]
CHECKS = """import json
from pathlib import Path

def test_shop():
    prices=json.loads(Path("rates.json").read_text())
    counts=json.loads(Path("counts.json").read_text())
    assert prices=={"apple":7,"pear":11}
    assert counts=={"apple":3,"pear":2}
    if Path("invoice.json").exists():
        assert json.loads(Path("invoice.json").read_text())=={"apple":21,"pear":22,"total":43}
"""


def apply_data(root, files, raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != set(files):
        raise ValueError("unexpected files")
    for name in files:
        fields = data[name]
        if (
            not isinstance(fields, dict)
            or len(fields) > 3
            or not set(fields) <= {"apple", "pear", "total"}
            or not all(type(v) is int and 0 <= v <= 9999 for v in fields.values())
        ):
            raise ValueError("invalid field")
    for name in files:
        (root / name).write_text(json.dumps(data[name], sort_keys=True) + "\n", encoding="utf8")


class Session:
    def __init__(self, model):
        self.model = model
        self.runs = SimpleNamespace(path=":memory:")
        self.driver = Driver()
        self.planner = Planner()
        self.center = TaskCenter(self)
        self.work = {}
        self.answers = {}
        self.calls = 0
        self.tokens = 0

    def services(self, name):
        return {"flow_driver": self.driver, "team_planner": self.planner}.get(name)

    async def history(self, key):
        return SimpleNamespace(
            messages=[SimpleNamespace(role="assistant", content=self.answers[key])]
        )

    async def set_workspace(self, key, path):
        self.work[key] = Path(path)

    async def stream(self, key, goal, route):
        root = self.work[key]
        review = bool(await self.center.rows("SELECT job FROM reviews WHERE job=?", key))
        if not review:
            files = ["invoice.json"] if GOALS[1] in goal else ["rates.json", "counts.json"]
            base = {
                name: json.loads((root / name).read_text())
                for name in ("rates.json", "counts.json")
            }
            # 只传合成目标与数据，排除本地路径、测试输出和环境信息。
            task = GOALS[1] if len(files) == 1 else GOALS[0]
            goal = (
                task
                + " 只输出 JSON 对象，顶层键为需要写入的文件全名，值为对应数据对象。现状："
                + json.dumps(base)
            )
        if self.calls >= 8:
            raise RuntimeError("request ceiling")
        self.calls += 1
        reply = await self.model.ainvoke(goal)
        if reply.response_metadata.get("finish_reason") != "stop":
            raise RuntimeError("incomplete")
        self.tokens += (reply.usage_metadata or {}).get("total_tokens", 0)
        self.answers[key] = reply.content
        if not review:
            apply_data(root, files, reply.content)
        await self.center.finish(Turn(key, status="done", review=review, finish_reason="stop"))
        yield "done"


async def assess(root, model):
    await command(root, "init", "-b", "main")
    await command(root, "config", "user.name", "Fixture")
    await command(root, "config", "user.email", "test@example.invalid")
    (root / "tests").mkdir()
    (root / "tests/test_shop.py").write_text(CHECKS)
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    for name in ("rates.json", "counts.json"):
        (root / name).write_text("{}\n")
    await command(root, "add", ".")
    await command(root, "commit", "-m", "fixture")
    s = Session(model)
    await s.center.start()
    try:
        flows = await s.planner.create(
            s.center.dev,
            root_of(root),
            GOALS,
            [[], [1]],
            [["rates.json", "counts.json"], ["invoice.json"]],
            "",
        )
        for f in reversed(flows):
            permit = {k: f.get(k) for k in ("root", "base", "branch", "repo", "start", "job")}
            await s.driver.configure(
                s.center,
                f["id"],
                dict(
                    permit,
                    mode="integrate",
                    confirm=True,
                    upstream=f["plan"]["depends"],
                    attempts=1,
                ),
            )
        for f in flows:
            while s.driver.state(f["id"])["running"]:
                await asyncio.sleep(0.1)
            if (await load(s.center, f["id"]))["phase"] != "merged":
                raise RuntimeError("integration")
        if json.loads((root / "invoice.json").read_text()) != {
            "apple": 21,
            "pear": 22,
            "total": 43,
        } or await command(root, "status", "--porcelain"):
            raise RuntimeError("final state")
        print(
            "DeepSeek tasks 2/2 integrated, files 3, clean tree, calls", s.calls, "tokens", s.tokens
        )
    finally:
        await s.center.stop()


async def main():
    logging.disable(logging.CRITICAL)
    try:
        profile = development(config)
        settings = ModelSettings.from_app_config()
        if not profile or (settings.base_url, settings.api_key, settings.model) != (
            profile["base_url"],
            profile["api_key"],
            profile["model"],
        ):
            raise ValueError("profile")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "fixture"
            root.mkdir()
            async with asyncio.timeout(210):
                await assess(root, build_model(settings))
    except Exception as exc:
        print("验收失败", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
