import sqlite3

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.prompt_view import recall_result
from app.agent.turn import Turn, current_turn
from app.harness.events import HistoryMessage, HistoryView
from app.plugins.builtin.store.runs import Runs

pytestmark = pytest.mark.anyio


async def test_preserve_exchange_across_restart_and_deletion(tmp_path):
    plugin = pytest.importorskip("app.plugins.presets.context_manager")
    context_manage, project = plugin.context_manage, plugin.project
    path = str(tmp_path / "j.db")
    db = Runs(path)
    await db.open()
    original = "重入测试" + "x" * 7500 + "end"
    messages = [
        HumanMessage(content="goal"),
        AIMessage(content="", tool_calls=[dict(name="read", id="call", args={"path": "a.py"})]),
        ToolMessage(content=original, tool_call_id="call"),
        AIMessage(content="done"),
        HumanMessage(content="next"),
    ]
    turn = Turn("t", journal=db)
    token = current_turn.set(turn)
    try:
        assert (await project(turn, messages))[0] == messages
        ref = (await db.list_shards("t", "重入测试"))[0]["ref"]
        assert len(await db.list_shards("t", "重入")) == 1
        assert not await db.set_reference("other", ref, "drop", "")
        assert "不存在" in await db.read_shard("other", ref)
        assert "受保护" in await context_manage.ainvoke(
            dict(action="drop", ref=(await db.list_shards("t"))[0]["ref"])
        )
        for mode in ("compress", "drop", "restore", "auto"):
            await context_manage.ainvoke(dict(action=mode, ref=ref, summary="short"))
            view, _ = await project(turn, messages, 3)
            if mode == "compress":
                assert "short" in view[1].content
            if mode == "restore":
                assert view == messages
            else:
                assert not any(m.type == "tool" or getattr(m, "tool_calls", []) for m in view)
        await db.db.close()
        turn.journal = db = Runs(path)
        await db.open()
        assert "end" in await context_manage.ainvoke(dict(action="read", ref=ref, offset=6000))
        assert "end" in await recall_result.ainvoke(dict(ref="call", offset=7400))
        for sql in ["UPDATE shards SET raw='x'", "DELETE FROM shards"]:
            with pytest.raises(sqlite3.IntegrityError):
                await db.db.execute(sql)
            await db.db.rollback()
        await db.delete("t")
        assert not await db.list_shards("t")
        assert not await db.recall_tool("t", "call")
        assert (await db.db.execute_fetchall("SELECT count(*) FROM shards")) == [(4,)]
    finally:
        current_turn.reset(token)
        await db.db.close()


async def test_independent_page(tmp_path):
    db = Runs(str(tmp_path / "c.db"))
    await db.open()
    try:
        await db.db.execute("CREATE TABLE checkpoints(thread_id, checkpoint_ns, checkpoint_id)")
        await db.db.execute("INSERT INTO checkpoints VALUES ('t','','2')")
        await db.db.commit()
        view = HistoryView(
            messages=[HistoryMessage(role="user", content=str(i) * 5000) for i in range(8)]
        )
        await db.cache_history("t", "2", view)
        assert not await db.history_page("t", "1", 1, None, True)
        page = await db.history_page("t", "2", 2, 5, True)
        assert page.start == page.next_before == 3
        assert page.messages[0].truncated and page.messages[1].content == "4" * 4000
        await db.cache_history("t", "1", HistoryView())
        assert (await db.history_page("t", "2", 2, 2, False)).messages == view.messages[:2]
    finally:
        await db.db.close()


@pytest.mark.parametrize("disabled", ["*", "context_manager", "missing", "replace"])
async def test_optional_service(monkeypatch, disabled):
    from types import SimpleNamespace

    from app.kernel import Context
    from app.plugins import preset_loader
    from app.plugins.builtin import toolbox

    ctx = Context()
    ctx.provide("runs", object())
    await ctx.plugin(toolbox.plugin)
    monkeypatch.setenv("R_AGENT_DISABLE_PRESETS", disabled)

    async def project(turn, messages, cut):
        return messages, "new"

    def replacement(c):
        c.provide("context_projector", project)
        c.tools.register(SimpleNamespace(name="context_manage"))

    if disabled == "missing":
        monkeypatch.setattr(preset_loader, "PRESETS", ("absent",))
    if disabled == "replace":
        import importlib

        monkeypatch.setattr(preset_loader, "PRESETS", ("context_manager",))
        monkeypatch.setattr(
            importlib,
            "import_module",
            lambda name: SimpleNamespace(
                plugin=dict(name="preset/other", apply=replacement, inject=["tools"])
            ),
        )
    await preset_loader.install(ctx)
    assert ctx.get("context_projector") == (project if disabled == "replace" else None)


async def test_switch_and_rollback(monkeypatch):
    from types import SimpleNamespace

    from app.common.exceptions import InvalidInput
    from app.kernel import Context
    from app.plugins import preset_loader
    from app.plugins.builtin import toolbox

    ctx = Context()
    ctx.provide("runs", object())
    chat = SimpleNamespace(active={}, maintenance=set())
    ctx.provide("chat", chat)
    await ctx.plugin(toolbox.plugin)
    monkeypatch.setenv("R_AGENT_DISABLE_PRESETS", "")
    await preset_loader.install(ctx)
    manager = ctx.get("preset_manager")
    name = "context_manager"
    try:
        if not ctx.get("context_projector"):
            pytest.skip("预置包缺失")
        await manager.change(name, "disable")
        assert ctx.get("context_projector") is None and not ctx.tools.get("context_manage")
        await manager.change(name, "enable")
        await manager.change(name, "reload")
        old = ctx.get("context_projector")
        assert old and ctx.tools.get("context_manage")
        chat.active["x"] = True
        with pytest.raises(InvalidInput):
            await manager.change(name, "disable")
        chat.active.clear()
        monkeypatch.setattr(
            manager, "read", lambda *a: (dict(name="invalid", apply=lambda c: None), None)
        )
        with pytest.raises(InvalidInput):
            await manager.change(name, "reload")
        assert ctx.get("context_projector") is old and ctx.tools.get("context_manage")
    finally:
        await ctx.fiber.dispose()
