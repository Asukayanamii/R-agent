import sqlite3

import pytest

from app.harness.events import HistoryMessage, HistoryView
from app.plugins.builtin.store.runs import Runs

pytestmark = pytest.mark.anyio


async def test_projection_restart_and_interrupted_update(tmp_path):
    path = str(tmp_path / "test.db")
    store = Runs(path)
    await store.open()
    view = HistoryView(
        messages=[HistoryMessage(role="user", content="x" * 5000, id=str(i)) for i in range(10)]
    )
    try:
        await store.db.execute("CREATE TABLE checkpoints(thread_id,checkpoint_ns,checkpoint_id)")
        await store.db.execute("INSERT INTO checkpoints VALUES('t','','a')")
        await store.db.commit()
        assert await store.cache_history("t", "a", view) == 10
        view.messages[0].content = "changed"
        view.messages.append(HistoryMessage(role="assistant", content="next"))
        await store.db.executescript("""
            INSERT INTO checkpoints VALUES('t','','b');
            CREATE TRIGGER interrupt BEFORE INSERT ON history_rows WHEN new.pos=10
            BEGIN SELECT RAISE(ABORT,'interrupted'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError):
            await store.cache_history("t", "b", view)
        await store.db.execute("DROP TRIGGER interrupt")
    finally:
        await store.db.close()
    store = Runs(path)
    await store.open()
    try:
        old = await store.history_page("t", "a", 20, None, False)
        assert len(old.messages) == 10 and old.messages[0].content == "x" * 5000
        assert await store.cache_history("t", "b", view) == 2
        assert await store.cache_history("t", "b", view) == 0
        assert (await store.history_page("t", "b", 20, None, True)).messages[-1].content == "next"
        await store.db.execute("UPDATE history_rows SET full='bad' WHERE pos=0")
        await store.db.commit()
        assert await store.history_page("t", "b", 20, None, False) is None
        assert await store.cache_history("t", "b", view) == 11
        view.messages.pop()
        await store.cache_history("t", "b", view)
        assert await store.db.execute_fetchall("SELECT count(*) FROM history_rows") == [(10,)]
    finally:
        await store.db.close()


async def test_graph_append_skips_prefix(tmp_path, monkeypatch):
    from app.kernel import Context
    from app.plugins.builtin.store import context
    from benchmarks.turns import seed, setup

    ctx = Context()
    try:
        service = await setup(ctx, tmp_path)
        await seed(service, tmp_path, "text", 0)
        lengths = []
        original = context.build_history

        def measure(values):
            lengths.append(len(values["messages"]))
            return original(values)

        monkeypatch.setattr(context, "build_history", measure)
        for message in ("a", "b", "tool", "c", "tool"):
            assert "message_end" in [e.type async for e in service.stream("text", message)]
        assert lengths == [2, 2, 4, 2, 4]
        version = await service.runs.latest_checkpoint("text")
        page = await service.runs.history_page("text", version, 20, None, False)
        assert page.messages == (await service.history("text")).messages
    finally:
        await ctx.fiber.dispose()


def test_replacement_invalidates_append_proof():
    from langchain_core.messages import HumanMessage

    from app.agent.turn import Turn, current_turn
    from app.plugins.builtin.loop import MessageChannel, _merge_messages

    channel = MessageChannel(_merge_messages, snapshot_frequency=32)
    turn = Turn("t", before="a")
    token = current_turn.set(turn)
    try:
        channel.update([[HumanMessage(content="a", id="same")]])
        assert turn.appended == {0: "same"}
        channel.update([[HumanMessage(content="b", id="same")]])
        assert turn.appended is None
    finally:
        current_turn.reset(token)


async def test_reused_tool_id_rebuilds_previous_cards(tmp_path):
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage, ToolMessage

    from app.agent.messages import build_history
    from app.agent.turn import Turn

    store = Runs(str(tmp_path / "history.db"))
    await store.open()
    messages = []
    turn = Turn("t", final=SimpleNamespace(values={"messages": messages}))
    try:
        await store.db.execute("CREATE TABLE checkpoints(thread_id,checkpoint_ns,checkpoint_id)")
        for version, call in (("a", "same"), ("b", "other"), ("c", "same")):
            batch = [
                AIMessage(
                    content="", id="ai" + version, tool_calls=[dict(id=call, name="read", args={})]
                ),
                ToolMessage(content=version, id="tool" + version, tool_call_id=call),
                AIMessage(content="answer", id="result" + version),
            ]
            turn.appended = {i: m.id for i, m in enumerate(batch, len(messages))}
            messages.extend(batch)
            turn.after = version
            await store.db.execute("INSERT INTO checkpoints VALUES('t','',?)", (version,))
            await store.db.commit()
            assert await store.warm_history(turn) == (2 if version == "c" else 1)
            turn.before = version
        page = await store.history_page("t", "c", 20, None, False)
        assert page.messages == build_history(turn.final.values).messages
        assert page.messages[0].tool_calls[0].result == "c"
        await store.forget_thread("t")
        assert not await store.db.execute_fetchall("SELECT * FROM history_calls")
    finally:
        await store.db.close()
