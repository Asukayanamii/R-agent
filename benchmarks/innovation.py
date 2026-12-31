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
    from langchain_core.tools import tool

    from app.plugins.builtin.panels import Panel

    @tool
    def display(spec: Panel) -> str:
        """Display a table. Metric is a zero-based numeric column index."""
        return spec.title

    args = await generate(
        model,
        display,
        "Create a table named prices with columns Product, USD, metric 1, rows Tea 3 and Milk 5. Use numbers for prices.",
    )
    assert sum(row[1] for row in Panel.model_validate(args["spec"]).rows) == 8


CASES = {"panel": panel, "forge": forge, "discover": discover}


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
