"""真实模型仅接收合成工具名与测试文本。使用评测内置的确定性模块。"""

import asyncio
import logging

import wasmtime
from langchain_core.messages import ToolMessage

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.presets.wasm_tools import Runtime

# 将首个小写英文字母改为大写，其他字节保持不变。
EXAMPLE = """(module
(memory (export "memory") 1)
(func (export "run") (param i32) (result i32)
 i32.const 0 i32.const 0 i32.load8_u i32.const 32 i32.sub i32.store8
 local.get 0))"""


async def check():
    profile = development(config)
    settings = ModelSettings.from_app_config()
    if not profile or (settings.base_url, settings.api_key, settings.model) != (
        profile["base_url"],
        profile["api_key"],
        profile["model"],
    ):
        raise ValueError("profile")
    model = build_model(settings)
    tool = Runtime().tool("capitalize", bytes(wasmtime.wat2wasm(EXAMPLE)))
    user = "Call wasm_capitalize exactly once with text orbit739. Then reply only with its result."
    first = await model.bind_tools([tool]).ainvoke(user)
    if len(first.tool_calls) != 1:
        raise ValueError("call count")
    call = first.tool_calls[0]
    if call["name"] != tool.name or call["args"] != {"text": "orbit739"}:
        raise ValueError("arguments")
    result = await tool.ainvoke(call["args"])
    answer = await model.ainvoke(
        [("human", user), first, ToolMessage(content=result, tool_call_id=call["id"])]
    )
    if (
        result != "Orbit739"
        or answer.content.strip() != result
        or answer.response_metadata.get("finish_reason") != "stop"
    ):
        raise ValueError("answer")
    print(
        "DeepSeek WASM result OK, 2 calls, tokens",
        sum((m.usage_metadata or {}).get("total_tokens", 0) for m in [first, answer]),
    )


async def main():
    logging.disable(logging.CRITICAL)
    try:
        async with asyncio.timeout(130):
            await check()
    except Exception as exc:
        print("验收失败", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
