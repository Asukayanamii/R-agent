import asyncio
import json
import sys

import pytest
from langchain_core.tools import ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agent.runtime import current_workspace
from app.harness.fragment import StructureError
from app.kernel import Context
from app.plugins.builtin import approvals, toolbox
from app.plugins.builtin.outproc.client import ExternalError, StdioClient
from app.plugins.builtin.outproc.declaration import parse
from app.plugins.discover import PluginDiscovery, write_trust

pytestmark = pytest.mark.anyio


@pytest.fixture
async def ctx(tmp_path):
    token = current_workspace.set(tmp_path)
    root = Context()
    try:
        yield root
    finally:
        current_workspace.reset(token)
        await root.fiber.dispose()


@pytest.mark.parametrize("scoped", [False, True])
async def test_local_mcp_stdio(ctx, tmp_path, scoped, monkeypatch):
    monkeypatch.setenv("DEMO_PRIVATE_TOKEN", "do-not-forward")
    await ctx.plugin(toolbox.plugin, essential=True)
    await ctx.plugin(approvals.plugin, {"required": []})
    plugins = tmp_path / ".r-agent" / "plugins"
    plugins.mkdir(parents=True)
    script = tmp_path / "peer.py"
    script.write_text(
        """
import json,sys,os
assert 'DEMO_PRIVATE_TOKEN' not in os.environ
ready=False
for line in sys.stdin:
    req=json.loads(line)
    assert req['jsonrpc']=='2.0'
    if req['method']=='initialize':
        result={'protocolVersion':req['params']['protocolVersion'],'capabilities':{'tools':{}}}
    elif req['method']=='notifications/initialized':
        ready=True
        continue
    elif req['method']=='tools/list':
        assert ready
        if 'cursor' not in req['params']:
            print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'tools':[], 'nextCursor':'more'}}),flush=True)
            continue
        assert req['params']['cursor']=='more'
        result={'tools':[{'name':'echo','description':'Echo text','inputSchema':{'type':'object','properties':{'text':{'type':'string'}},'required':['text']}}]}
    elif req['method']=='tools/call':
        assert req['params']['name']=='echo'
        arg=req['params']['arguments']['text']
        result={'content':[{'type':'text','text':arg}]}
        if arg=='object':
            result={'structuredContent':{'value':42}}
        if arg=='error':
            result['isError']=True
    else:
        raise RuntimeError
    print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}),flush=True)
""",
        encoding="utf8",
    )
    (plugins / "demo.plugin.json").write_text(
        json.dumps(
            {
                "id": "test",
                "protocol": "mcp",
                "launch": {"command": sys.executable, "args": [str(script)]},
                "timeout_ms": 3000,
            }
        ),
        encoding="utf8",
    )
    options = {"workspace": tmp_path} if scoped else {"global_dir": plugins}
    discovery = PluginDiscovery(ctx, watch=False, **options)
    try:
        if scoped:
            assert (await discovery.scan()).pending
            assert ctx.tools.get("test__echo") is None
            write_trust(tmp_path, {"demo.plugin.json"})
        report = await discovery.scan()
        assert not report.failed
        assert ctx.tools.requires_approval("test__echo")
        if not scoped:
            # 第二份同名来源不得覆盖原先的工具或撤销已有审批。
            first = ctx.tools.get("test__echo")
            (plugins / "duplicate.plugin.json").write_bytes(
                (plugins / "demo.plugin.json").read_bytes()
            )
            assert (await discovery.scan()).failed
            assert ctx.tools.get("test__echo") is first
            assert ctx.tools.requires_approval("test__echo")
        echo = ctx.tools.get("test__echo")
        assert convert_to_openai_tool(echo)["function"]["parameters"]["required"] == ["text"]
        assert await echo.ainvoke({"text": "示例"}) == "示例"
        assert json.loads(await echo.ainvoke({"text": "object"})) == {"value": 42}
        with pytest.raises(ToolException, match="error"):
            await echo.ainvoke({"text": "error"})
        if scoped:
            token = current_workspace.set(tmp_path.parent)
            try:
                with pytest.raises(ToolException, match="授权工作区"):
                    await echo.ainvoke({"text": "other"})
            finally:
                current_workspace.reset(token)
    finally:
        await discovery.dispose()
    assert ctx.tools.get("test__echo") is None


async def test_client_timeout_and_close(tmp_path):
    script = "import time; time.sleep(10)"
    client = StdioClient(sys.executable, ["-c", script], timeout=0.08, mcp=True)
    await client.start()
    try:
        with pytest.raises(ExternalError, match="超时"):
            await client.call("initialize", {})
        assert not client._pending
    finally:
        await asyncio.wait_for(client.aclose(), 5)
    assert client.exit_code() is not None and client._pump.done() and client._stderr.done()


@pytest.mark.parametrize("timeout", [0, -1, "nan", "bad"])
async def test_reject_invalid_timeout(tmp_path, timeout):
    with pytest.raises(StructureError, match="timeout_ms"):
        parse(
            dict(id="bad", timeout_ms=timeout, launch=dict(command="ignored")),
            path=tmp_path / "bad.plugin.json",
        )
