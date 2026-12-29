from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import prompt_view
from app.agent.turn import Turn
from app.plugins.builtin.store import shards
from app.plugins.builtin.store.runs import Runs


@pytest.mark.anyio
async def test_reuse_and_edit(tmp_path, monkeypatch):
    project = pytest.importorskip("app.plugins.presets.context_manager").project
    db = Runs(str(tmp_path / "cache.db"))
    await db.open()
    messages = [HumanMessage("a", id="a"), AIMessage("b", id="b")]
    try:
        first = Turn(
            "t", journal=db, after="one", final=SimpleNamespace(values={"messages": messages})
        )
        refs = await db.capture(first, messages)
        seen = []
        pack = shards._pack

        def record(group):
            seen.append(group[0].id)
            return pack(group)

        monkeypatch.setattr(shards, "_pack", record)
        new = [m.model_copy() for m in messages] + [HumanMessage("c", id="c")]
        turn = Turn("t", journal=db, before="one", appended={2: "c"})
        await db.set_reference("t", refs[1][0], "compress", "summary")
        view, _ = await project(turn, new)
        assert seen == ["c"] and "summary" in view[1].content
        await db.set_reference("t", refs[1][0], "restore", "")
        view, _ = await project(turn, new, 2)
        assert view == new
        new[0] = HumanMessage("changed", id="a")
        edited = Turn("t", journal=db, before="one", appended=None)
        assert (await db.capture(edited, new))[0][0] != refs[0][0]
        assert seen == ["c", "a", "b", "c"]
        await db.forget_thread("t")
        assert not db.shard_prefixes
    finally:
        await db.db.close()


@pytest.mark.anyio
async def test_cut_preserves_exchange_and_goal():
    project = pytest.importorskip("app.plugins.presets.context_manager").project
    db = Runs(":memory:")
    await db.open()
    try:
        messages = [
            HumanMessage("first"),
            AIMessage("unused"),
            HumanMessage("goal"),
            AIMessage("", tool_calls=[dict(name="read", args={}, id="call")]),
            ToolMessage("answer", tool_call_id="call"),
            AIMessage("done"),
        ]
        turn = Turn("t", journal=db)
        assert (await project(turn, messages, 4))[0] == [messages[0], *messages[2:]]
        assert (await project(turn, messages, 5))[0] == [messages[0], messages[2], messages[5]]
        assert (await project(turn, []))[0] == []
    finally:
        await db.db.close()


def test_token_cache_bounded_and_encoding_specific(monkeypatch):
    monkeypatch.setattr(
        prompt_view,
        "_encoding",
        lambda name: SimpleNamespace(encode_ordinary=list) if name else None,
    )
    monkeypatch.setenv("AGENT_TOKEN_ENCODING", "")
    turn = Turn("t")
    message = HumanMessage("x" * 800)
    first = prompt_view.measure(turn, [], "", "", [message])
    assert first == prompt_view.measure(turn, [], "", "", [message])
    monkeypatch.setenv("AGENT_TOKEN_ENCODING", "exact")
    assert prompt_view.measure(turn, [], "", "", [message]) == 800
    assert turn.counted_chars == 1600
    prompt_view.measure(turn, [], "", "", [HumanMessage("z" * 1_000_001)])
    assert turn.counted_chars == 1600 and "text_counts" not in turn.report()
