"""隔离验收。临时仓库内仅允许由 AST 验证的算术表达式，不执行模型代码。"""

import ast
import asyncio
import json
import logging
import operator
import tempfile
from pathlib import Path
from time import monotonic

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.builtin.tasks.development import command
from app.plugins.presets.team_planner import Planner


def validate(expression):
    body = ast.parse(expression, mode="eval").body
    if (
        not isinstance(body, ast.BinOp)
        or not isinstance(body.left, ast.Name)
        or not isinstance(body.right, ast.Name)
    ):
        return False
    if (body.left.id, body.right.id) != ("a", "b"):
        return False
    fn = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}.get(type(body.op))
    return bool(fn) and all(fn(a, b) == a + b for a, b in ((2, 3), (-1, 1), (0, 0), (11, -6)))


async def run(model):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        await command(root, "init", "-b", "main")
        source = root / "calc.py"
        source.write_text("def add(a,b): return a-b\n")
        await command(root, "add", "calc.py")
        await command(
            root,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "fixture",
        )
        started = monotonic()
        plan = await Planner().suggest(
            model, None, str(root), "修复 calc.py 的加法并由另一位测试者验收，请拆成两个先后任务。"
        )
        goal = (
            "Fix this addition function. Return only JSON object with key expression, a single Python binary expression using variables a and b.\n"
            + source.read_text()
        )
        answer = await model.ainvoke(goal)
        expression = json.loads(answer.content)["expression"]
        if answer.response_metadata.get("finish_reason") != "stop" or not validate(expression):
            raise RuntimeError("failed acceptance")
        source.write_text(
            "def add(a,b): return " + ast.unparse(ast.parse(expression, mode="eval")) + "\n"
        )
        await command(root, "diff", "--check")
        if not await command(root, "diff", "--", "calc.py"):
            raise RuntimeError("no patch")
        print(
            "tasks",
            len(plan["goals"]),
            "arithmetic checks 4/4, git diff OK, seconds",
            round(monotonic() - started, 2),
            "repair tokens",
            (answer.usage_metadata or {}).get("total_tokens"),
        )


async def main():
    logging.disable(logging.CRITICAL)
    try:
        settings = ModelSettings.from_app_config()
        profile = development(config)
        if (
            not profile
            or profile["base_url"] != settings.base_url
            or profile["api_key"] != settings.api_key
        ):
            raise ValueError("profile")
        async with asyncio.timeout(130):
            await run(build_model(settings))
    except Exception as exc:
        print("验收失败", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
