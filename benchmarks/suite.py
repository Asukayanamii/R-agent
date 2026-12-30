"""显式付费的工程回归套件。仅向模型发送合成材料。"""

import argparse
import asyncio
import contextlib
import io
import json
import logging
import tempfile
from pathlib import Path
from time import monotonic

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.builtin.tasks.development import command
from benchmarks import acceptance, engineering, repository


class Meter:
    def __init__(self, model):
        self.model = model
        self.calls = self.tokens = 0
        self.complete = True

    async def ainvoke(self, *args, **kwargs):
        self.calls += 1
        answer = await self.model.ainvoke(*args, **kwargs)
        count = (answer.usage_metadata or {}).get("total_tokens")
        if count is None:
            self.complete = False
        else:
            self.tokens += count
        return answer


async def migrate(root, model):
    await command(root, "init", "-b", "main")
    path = root / "services.json"
    old = [
        dict(name=n, seconds=t, enabled=v)
        for n, t, v in [("api", 1.25, True), ("worker", 0, False), ("sync", 3, True)]
    ]
    path.write_text(json.dumps(old) + "\n")
    await command(root, "add", "services.json")
    answer = await model.ainvoke(
        "将旧配置转换为按 name 索引的 JSON 对象。每项仅保留 enabled 和整数 timeout_ms。0 秒也保留。只返回 JSON。\n"
        + path.read_text()
    )
    data = json.loads(answer.content)
    expected = {
        r["name"]: dict(enabled=r["enabled"], timeout_ms=int(r["seconds"] * 1000)) for r in old
    }
    if answer.response_metadata.get("finish_reason") != "stop" or json.dumps(
        data, sort_keys=True
    ) != json.dumps(expected, sort_keys=True):
        raise ValueError("migration")
    path.write_text(json.dumps(data) + "\n")
    await command(root, "diff", "--check")


async def arithmetic(root, model):
    await acceptance.run(model)


CASES = {
    "arithmetic": arithmetic,
    "migration": migrate,
    "repository": repository.assess,
    "engineering": engineering.assess,
}


def summarize(rows, previous):
    passed = {r["case"] for r in rows if r["ok"]}
    return dict(
        cases=rows,
        success_rate=len(passed) / len(rows),
        regressions=sorted({r["case"] for r in previous if r["ok"]} - passed),
    )


async def run(model, previous=()):
    rows = []
    for name, case in CASES.items():
        meter = Meter(model)
        start = monotonic()
        failure = None
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "fixture"
            root.mkdir()
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    async with asyncio.timeout(300):
                        await case(root, meter)
            except Exception as error:
                failure = type(error).__name__
        rows.append(
            dict(
                case=name,
                ok=failure is None,
                error=failure,
                seconds=round(monotonic() - start, 2),
                calls=meter.calls,
                tokens=meter.tokens if meter.complete and not failure else None,
                human_interventions=0,
            )
        )
    return summarize(rows, previous)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    settings = ModelSettings.from_app_config()
    profile = development(config)
    if not profile or (settings.base_url, settings.api_key, settings.model) != (
        profile["base_url"],
        profile["api_key"],
        profile["model"],
    ):
        raise SystemExit("未配置本机开发模型")
    previous = (
        json.loads(args.baseline.read_text(encoding="utf-8-sig"))["cases"] if args.baseline else []
    )
    report = asyncio.run(run(build_model(settings), previous))
    result = json.dumps(report)
    if args.output:
        with args.output.open("x", encoding="utf8") as out:
            print(result, file=out)
    print(result)
    raise SystemExit(int(report["success_rate"] != 1 or bool(report["regressions"])))
