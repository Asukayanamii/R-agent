import hashlib
import json

import pytest
from langchain_core.tools import ToolException

from app.common.exceptions import InvalidInput
from app.kernel import Context
from app.plugins import preset_loader
from app.plugins.builtin import approvals, toolbox

wasm = pytest.importorskip("wasmtime")
tools = pytest.importorskip("app.plugins.presets.wasm_tools")
pytestmark = pytest.mark.anyio
ECHO = '(module (memory (export "memory") 1) (func (export "run") (param i32) (result i32) local.get 0))'


def binary(wat):
    return bytes(wasm.wat2wasm(wat))


async def test_pinned_lifecycle(tmp_path, monkeypatch):
    code = binary(ECHO)
    path = tmp_path / "echo.wasm"
    path.write_bytes(code)
    monkeypatch.setenv("R_AGENT_WASM_DIR", str(tmp_path))
    monkeypatch.setenv("R_AGENT_WASM_ALLOW", json.dumps({"echo": hashlib.sha256(code).hexdigest()}))
    monkeypatch.setenv("R_AGENT_DISABLE_PRESETS", "")
    monkeypatch.setattr(preset_loader, "PRESETS", ("wasm_tools",))
    ctx = Context()
    try:
        await ctx.plugin(toolbox.plugin)
        await ctx.plugin(approvals.plugin, {"required": []})
        await preset_loader.install(ctx)
        manager = ctx.get("preset_manager")
        tool = ctx.tools.get("wasm_echo")
        assert tool and ctx.get("approvals").requires(tool.name)
        path.write_bytes(b"unapproved")
        assert await tool.ainvoke({"text": "汉字 abc"}) == "汉字 abc"
        with pytest.raises(InvalidInput):
            tools.configured_modules()
        await manager.change("wasm_tools", "disable")
        assert not ctx.tools.get(tool.name) and not ctx.get("approvals").requires(tool.name)
    finally:
        await ctx.fiber.dispose()


@pytest.mark.parametrize(
    "wat",
    [
        ECHO.replace("(module", '(module (import "host" "open" (func))'),
        ECHO.replace("local.get 0", "(loop br 0) local.get 0"),
        ECHO.replace("1)", "40)"),
        ECHO.replace("local.get 0", "i32.const 17000"),
        ECHO.replace("local.get 0", "i32.const -1"),
    ],
)
async def test_worker_limits(wat):
    runtime = tools.Runtime()
    with pytest.raises(ToolException):
        await runtime.execute(binary(wat), "abc")
    assert await runtime.execute(binary(ECHO), "next") == "next"


async def test_input_limit_and_names(monkeypatch, tmp_path):
    with pytest.raises(ToolException, match="输入"):
        await tools.Runtime().execute(binary(ECHO), "汉" * 6000)
    monkeypatch.setenv("R_AGENT_WASM_DIR", str(tmp_path))
    monkeypatch.setenv("R_AGENT_WASM_ALLOW", '{"../demo":"bad"}')
    with pytest.raises(InvalidInput):
        tools.configured_modules()
