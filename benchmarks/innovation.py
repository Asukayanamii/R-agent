"""显式本机开发模型验收。只发合成任务与受限工具定义，不执行模型生成的代码。"""

import argparse
import asyncio
import logging

from langchain_core.messages import HumanMessage

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development


async def generate(model, tool, instruction):
    result = await model.bind_tools([tool]).ainvoke(
        [HumanMessage(content="Call the provided tool exactly once. " + instruction)]
    )
    assert len(result.tool_calls) == 1 and result.tool_calls[0]["name"] == tool.name
    return result.tool_calls[0]["args"]


async def discover(model):
    from app.plugins.builtin.capabilities import assess, capability_check

    args = await generate(
        model, capability_check, "Check these exact identifiers in order: read, orbital_map."
    )
    rows = assess({"read": "read file"}, **args)
    assert [r["gap"] for r in rows] == [False, True]


async def forge(model):
    from app.plugins.presets.forge import forge_tool
    from app.plugins.tool_spec import ToolSpec

    args = await generate(
        model,
        forge_tool,
        "Create a pure text tool named clean_text. Strip outer whitespace then uppercase. Include one test.",
    )
    assert ToolSpec.model_validate(args["spec"]).run(" red fox  ") == "RED FOX"


async def panel(model):
    from app.plugins.builtin.panels import Panel
    from app.plugins.presets.worksheets import create_sheet as display

    args = await generate(
        model,
        display,
        "Create a table named prices with columns Product, USD, metric 1, rows Tea 3 and Milk 5. Use numbers for prices.",
    )
    assert sum(row[1] for row in Panel.model_validate(args["spec"]).rows) == 8


async def council(model):
    from app.plugins.presets.council import Question, debate

    result = await debate(
        model,
        "synthetic",
        None,
        Question(
            topic="离线笔记工具应选单个 JSON 文件还是 SQLite？需支持全文搜索。",
            roles=["架构师", "测试工程师"],
        ),
    )
    assert result["calls"] == 5 and len(result["objections"]) == 2 and result["decision"]
    print("5 calls, tokens", result["tokens"])


async def package(model):
    import json

    from app.plugins.presets.forge import forge_tool
    from app.plugins.presets.packs import validate
    from app.plugins.tool_spec import ToolSpec

    args = await generate(
        model,
        forge_tool,
        "Make a text utility named small_text that strips whitespace then lowercases, with one example.",
    )
    payload = json.dumps(dict(api="capability:v1", items=[dict(kind="tool", spec=args["spec"])]))
    preview = validate(None, payload)
    loaded = validate(None, preview.model_dump_json())
    assert ToolSpec.model_validate(loaded.items[0].spec).run(" PiNK ") == "pink"


CASES = {
    "package": package,
    "council": council,
    "panel": panel,
    "forge": forge,
    "discover": discover,
}


async def run(case):
    settings = ModelSettings.from_app_config()
    p = development(config)
    if not p or (settings.api_key, settings.base_url, settings.model) != (
        p["api_key"],
        p["base_url"],
        p["model"],
    ):
        raise SystemExit("需要本地开发配置")
    async with asyncio.timeout(120):
        await CASES[case](build_model(settings))
    print(case, "passed")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("case", choices=CASES)
    asyncio.run(run(parser.parse_args().case))
