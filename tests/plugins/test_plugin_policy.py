import sys

import pytest

from app.harness.fragment import StructureError
from app.kernel import Context
from app.plugins.builtin import plugin_policy
from app.plugins.builtin.outproc import _declared_tools, client
from app.plugins.discover import PluginDiscovery


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["isolated", "typo"])
async def test_fail_closed(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("R_AGENT_PLUGIN_POLICY", mode)
    ctx = Context()
    await ctx.plugin(plugin_policy.plugin, essential=True)
    monkeypatch.setenv("R_AGENT_PLUGIN_POLICY", "trusted")
    marker = tmp_path / "marker"
    (tmp_path / "third.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()")
    (tmp_path / "remote.plugin.json").write_text("{}")
    discovery = PluginDiscovery(ctx, global_dir=tmp_path, workspace=None, watch=False)
    try:
        report = await discovery.scan()
        assert len(report.failed) == 2 and all(
            "PLUGIN_POLICY" in error for _, error in report.failed
        )
        assert not marker.exists()
    finally:
        await discovery.dispose()
        await ctx.fiber.dispose()


def test_stdio_policy():
    active = plugin_policy.PluginPolicy("stdio")
    active.require("stdio")
    with pytest.raises(StructureError):
        active.require("python")
    with pytest.raises(client.ExternalError):
        _declared_tools({"tools": [{}] * 129})


@pytest.mark.anyio
async def test_frame_and_concurrency_limits(monkeypatch):
    monkeypatch.setattr(client, "MAX_FRAME", 1024)
    monkeypatch.setattr(client, "MAX_PENDING", 1)
    import asyncio

    peer = client.StdioClient(sys.executable, ["-c", "import time; time.sleep(5)"])
    await peer.start()
    try:
        with pytest.raises(client.ExternalError, match="消息过大"):
            await peer.call("send", {"text": "z" * 1024})
        task = asyncio.create_task(peer.call("wait"))
        await asyncio.sleep(0.02)
        with pytest.raises(client.ExternalError, match="并发"):
            await peer.call("wait")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not peer._pending
    finally:
        await peer.aclose()


@pytest.mark.anyio
async def test_large_response_terminates_peer(monkeypatch):
    monkeypatch.setattr(client, "MAX_FRAME", 1024)
    peer = client.StdioClient(
        sys.executable, ["-c", "input();print('x'*2048,flush=True);input()"], timeout=5
    )
    await peer.start()
    try:
        with pytest.raises(client.ExternalError, match="响应超出"):
            await peer.call("probe")
    finally:
        await peer.aclose()
    assert peer.exit_code() is not None


def test_shared_quotas(monkeypatch):
    from langchain_core.tools import ToolException

    monkeypatch.setenv("R_AGENT_PLUGIN_PEERS", "1")
    monkeypatch.setenv("R_AGENT_PLUGIN_CALLS", "2")
    monkeypatch.setenv("R_AGENT_PLUGIN_SOURCE_CALLS", "1")
    q = plugin_policy.configured().quotas
    release = q.reserve()
    with pytest.raises(StructureError):
        q.reserve()
    release()
    release()
    with q.lease("stdio:x"):
        with pytest.raises(ToolException), q.lease("stdio:x"):
            pytest.fail()
        with q.lease("wasm:x"):
            with pytest.raises(ToolException), q.lease("catalog:x"):
                pytest.fail()
    assert q.snapshot()["rejected"] == dict(process=1, source=1, **{"global": 1})
    assert not q.calls and q.peers == 0


@pytest.mark.anyio
async def test_wasm_shares_slots(monkeypatch):
    from langchain_core.tools import ToolException

    wasm = pytest.importorskip("app.plugins.presets.wasm_tools")
    monkeypatch.setenv("R_AGENT_PLUGIN_CALLS", "1")
    q = plugin_policy.configured().quotas
    with q.lease("stdio:x"):
        with pytest.raises(ToolException, match="总并发"):
            await wasm.Runtime(q).tool("demo", b"").ainvoke(dict(text="hello"))
    assert not q.calls
