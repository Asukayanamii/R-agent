"""python -m benchmarks.repository。仅在受信任的本仓库运行，使用隔离副本。"""

import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.builtin.project import run
from app.plugins.builtin.tasks.development import command

# 修复候选均由测试作者提供。模型不能写入路径、补丁、测试或命令。
CASES = {
    "step": ("schedule.py", 'step=item["step"] + 1', 'step=item["step"]', "increment", "retain"),
    "cutoff": ("memory_vectors.py", "score >= 0.08", "score < 0.08", "at_least", "below"),
    "ranking": ("memory_search.py", '-h["score"]', 'h["score"]', "descending", "ascending"),
}
TESTS = [
    "tests/plugins/test_schedule.py::test_sequence",
    "tests/plugins/test_vectors.py::test_optional_vectors",
    "tests/plugins/test_memory_benchmark.py::test_memory_quality",
]
PROMPT = """Select a fix for each regression. Respond with JSON only, exactly keys step, cutoff, ranking.
A repeat job starts at 1 but its next run remains 1. Which step update: retain or increment?
Similarities of 0.90 should pass, 0.02 should fail, 0.08 should pass. Which cutoff at 0.08: at_least or below?
The highest scoring match must appear first. Which ranking: ascending or descending?"""


def choose(payload):
    data = json.loads(payload)
    if not isinstance(data, dict) or data.keys() != CASES.keys():
        raise ValueError("keys")
    result = {}
    for key, (_, correct, wrong, yes, no) in CASES.items():
        if data[key] not in (yes, no):
            raise ValueError("choice")
        result[key] = correct if data[key] == yes else wrong
    return result


async def check(root, broken):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "COMSPEC",
            "WINDIR",
        }
    }
    env.update(SQLITE_PATH=":memory:", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    result = await run(
        root,
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "pytest",
            "-p",
            "anyio.pytest_plugin",
            "-p",
            "no:cacheprovider",
            "-q",
            "--tb=no",
            *TESTS,
        ],
        90,
        env=env,
    )
    expected = "3 failed" if broken else "3 passed"
    if result["code"] != int(broken) or expected not in result["output"]:
        raise RuntimeError("unexpected test result")


async def assess(root, model):
    source = Path(__file__).resolve().parents[1]
    await command(root, "clone", "--no-hardlinks", "--quiet", "--single-branch", str(source), ".")
    folder = root / "app" / "plugins" / "presets"
    for name, correct, wrong, _, _ in CASES.values():
        path = folder / name
        text = path.read_text(encoding="utf8")
        if text.count(correct) != 1:
            raise ValueError("fixture changed")
        path.write_text(text.replace(correct, wrong), encoding="utf8")
    await check(root, True)
    await command(root, "add", "--", "app/plugins/presets")
    reply = await model.ainvoke(PROMPT)
    if reply.response_metadata.get("finish_reason") != "stop":
        raise ValueError("incomplete response")
    fixes = choose(reply.content)
    for key, (name, _, wrong, _, _) in CASES.items():
        path = folder / name
        text = path.read_text(encoding="utf8")
        if text.count(wrong) != 1:
            raise ValueError("ambiguous patch")
        path.write_text(text.replace(wrong, fixes[key]), encoding="utf8")
    await command(root, "diff", "--check")
    await check(root, False)
    if await command(root, "diff", "HEAD", "--name-only"):
        raise RuntimeError("unrestored files")
    print(
        "isolated repository",
        await command(root, "rev-parse", "--short", "HEAD"),
        "3 failed -> 3 passed, diff clean, tokens",
        (reply.usage_metadata or {}).get("total_tokens"),
    )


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
        with tempfile.TemporaryDirectory() as folder:
            async with asyncio.timeout(260):
                await assess(Path(folder), build_model(settings))
    except Exception as exc:
        print("验收失败", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
