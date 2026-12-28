"""真实 SQLite、临时工作区、零网络，覆盖增量重放、旧库迁移、变更保护。"""

import asyncio

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import ToolException

from app.agent.runtime import current_workspace
from app.agent.turn import Turn, current_turn
from app.common.exceptions import InvalidInput
from app.kernel import Context
from app.plugins.builtin.atomic_tools import apply_patch, edit_many, read_many
from benchmarks.turns import baseline, setup

pytestmark = pytest.mark.anyio


@pytest.fixture
async def service(tmp_path):
    ctx = Context()
    try:
        yield await setup(ctx, tmp_path)
    finally:
        await ctx.fiber.dispose()


async def test_sqlite_history_and_timeline_after_restart(tmp_path):
    ids = None
    for phase in range(2):
        ctx = Context()
        try:
            service = await setup(ctx, tmp_path)
            if phase == 0:
                await service.set_workspace("t", str(tmp_path))
                for message in ("plain", "tool"):
                    assert [e.type async for e in service.stream("t", message)][-1] == "message_end"
            runs = await service.runs.list("t")
            assert [r["checkpoints"] for r in runs] == [8, 5]
            assert runs[0]["model_calls"] == 2
            assert [s["kind"] for s in runs[0]["spans"]] == ["model", "tool", "model"]
            history = (await service.history("t")).messages
            assert [m.content for m in history if m.role == "user"] == ["plain", "tool"]
            tools = [c for m in history for c in m.tool_calls]
            assert len(tools) == 1 and "fixture.txt" in tools[0].result
            assert all(m.id for m in history)
            if phase:
                assert [m.id for m in history] == ids
            ids = [m.id for m in history]
        finally:
            await ctx.fiber.dispose()


async def test_early_close_in_another_task_releases_turn(service, tmp_path):
    await service.set_workspace("t", str(tmp_path))
    events = service.stream("t", "plain")
    assert (await anext(events)).type == "message_end"
    assert current_turn.get() is None
    with pytest.raises(InvalidInput):
        await service.compact("t")
    await asyncio.create_task(events.aclose())
    assert "t" not in service.active
    assert (await service.runs.list("t"))[0]["status"] == "cancelled"
    assert [e.type async for e in service.stream("t", "retry")][-1] == "message_end"


async def test_snapshot_boundary_keeps_history_and_earlier_branches(tmp_path):
    messages = [f"plain-{i}" for i in range(19)]
    for phase in range(2):
        ctx = Context()
        try:
            service = await setup(ctx, tmp_path)
            if not phase:
                await service.set_workspace("t", str(tmp_path))
                for text in messages:
                    assert [e.type async for e in service.stream("t", text)][-1] == "message_end"
            else:
                runs = await service.runs.list("t")
                dest = (await service.branch("t", runs[-4]["id"]))["thread_id"]
                assert [
                    m.content for m in (await service.history(dest)).messages if m.role == "user"
                ] == messages[:4]
            history = (await service.history("t")).messages
            assert [m.content for m in history if m.role == "user"] == messages
            assert len({m.id for m in history}) == len(messages) * 2
        finally:
            await ctx.fiber.dispose()


async def test_branch_does_not_rerun_tools(service, tmp_path):
    await service.set_workspace("t", str(tmp_path))
    for message in ("tool", "second"):
        assert [e async for e in service.stream("t", message)]
    run = (await service.timeline("t"))["runs"][-1]
    dest = (await service.branch("t", run["id"]))["thread_id"]
    assert [e.type async for e in service.stream(dest, "branch")] == ["message_end"]
    users = lambda history: [m.content for m in history.messages if m.role == "user"]
    assert users(await service.history(dest)) == ["tool", "branch"]
    assert users(await service.history("t")) == ["tool", "second"]


async def test_legacy_checkpoint_continues(service):
    rt = service._runner.runtime
    graph = baseline(rt).graph
    await graph.ainvoke(
        {"messages": [HumanMessage(content="legacy")]}, service._runner._config("legacy")
    )
    assert [e.type async for e in service.stream("legacy", "new")]
    assert [m.content for m in (await service.history("legacy")).messages] == [
        "legacy",
        "ok",
        "new",
        "ok",
    ]


async def test_patch_preflight_and_undo_preserve_user_edits(service, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_FILE_HISTORY", "1")
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"local\r\n")
    b.write_bytes(b"other")
    turn = Turn("t", workspace=str(tmp_path))
    request = [
        {"path": "a.txt", "old_string": "local", "new_string": "agent"},
        {"path": "b.txt", "old_string": "missing", "new_string": "edit"},
    ]
    token, active = current_workspace.set(tmp_path), current_turn.set(turn)
    try:
        with pytest.raises(ToolException):
            await apply_patch.ainvoke({"edits": request})
        assert a.read_bytes() == b"local\r\n"
        request[-1]["old_string"] = "other"
        await apply_patch.ainvoke({"edits": request})
        assert a.read_bytes() == b"agent\r\n"
        await service.runs.save(turn)
        assert len(await service.runs.diff("t", turn.id)) == 2
        b.write_bytes(b"user changed")
        with pytest.raises(InvalidInput):
            await service.runs.decide("t", turn.id, None, "undo", tmp_path)
        assert a.read_bytes() == b"agent\r\n"
        await service.runs.decide("t", turn.id, "a.txt", "undo", tmp_path)
        assert a.read_bytes() == b"local\r\n"
        assert b.read_bytes() == b"user changed"
    finally:
        current_workspace.reset(token)
        current_turn.reset(active)


async def test_private_file_history(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_FILE_HISTORY", "0")
    turn = Turn("t", workspace=str(tmp_path))
    token, active = current_workspace.set(tmp_path), current_turn.set(turn)
    try:
        source = tmp_path / "file.txt"
        source.write_text("one")
        await apply_patch.ainvoke(
            {"edits": [dict(path="file.txt", old_string="one", new_string="two")]}
        )
        assert source.read_text() == "two" and not turn.changes
    finally:
        current_workspace.reset(token)
        current_turn.reset(active)


async def test_batch_shares_scan_and_single_diff(tmp_path, monkeypatch):
    from app.plugins.builtin import atomic_tools

    token = current_workspace.set(tmp_path)
    try:
        (tmp_path / "a").write_bytes(b"a\nb\nc")
        calls = []
        scan = atomic_tools.windows
        monkeypatch.setattr(
            atomic_tools, "windows", lambda *a, **kw: (calls.append("scan"), scan(*a, **kw))[1]
        )
        out = await read_many.ainvoke({"reads": [{"path": "a", "offset": n} for n in [2, 1, 8]]})
        assert "超出范围" in out and calls == ["scan"]
        diff = atomic_tools.file_diff
        monkeypatch.setattr(
            atomic_tools, "file_diff", lambda *a: (calls.append("diff"), diff(*a))[1]
        )
        await edit_many.ainvoke(
            {
                "edits": [
                    dict(path="a", old_string=a, new_string=b) for a, b in [("a", "A"), ("A", "B")]
                ]
            }
        )
        assert calls == ["scan", "diff"]
        assert (tmp_path / "a").read_bytes() == b"B\nb\nc"
    finally:
        current_workspace.reset(token)


async def test_cached_history_is_versioned_by_checkpoint(service, tmp_path, monkeypatch):
    await service.set_workspace("s", str(tmp_path))
    assert [e async for e in service.stream("s", "hello")]
    runner = service._runner
    view, pending = await service.history_and_pending("s")
    assert len(view.messages) == 2 and not pending
    graph = runner.runtime.versions.current.graph
    await graph.aupdate_state(
        runner._config("s"),
        {"messages": [HumanMessage(content="later", id="later")]},
        as_node="agent",
    )
    view, _ = await service.history_and_pending("s")
    assert view.messages[-1].content == "later"
    await service.delete_thread("s")
    assert not (await service.history_and_pending("s"))[0].messages


async def test_merge_compatibility_and_frequency():
    from langchain_core.messages import RemoveMessage
    from langgraph.graph import add_messages

    from app.plugins.builtin.loop import MessageChannel, _merge_messages

    writes = [[HumanMessage(content=str(i), id=str(i))] for i in range(8)]
    for changes in (
        writes,
        writes + [[RemoveMessage(id="1")]],
        writes + [[HumanMessage(content="new", id="3")]],
    ):
        expected = []
        for write in changes:
            expected = add_messages(expected, write)
        assert _merge_messages([], changes) == expected
    channel = MessageChannel(_merge_messages, snapshot_frequency=32)
    channel.update([[HumanMessage(content="x" * 50000, id=str(i)) for i in range(50)]])
    assert channel.snapshot_frequency == 96
