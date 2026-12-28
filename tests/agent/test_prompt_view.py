from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.prompt_view import discover_tools, measure, recall_result, select, slim
from app.agent.turn import Turn, current_turn


@pytest.mark.anyio
async def test_discover_and_expand():
    t = Turn("a")
    token = current_turn.set(t)
    try:
        tools = [
            discover_tools,
            recall_result,
            SimpleNamespace(name="edit", description="替换文本"),
            SimpleNamespace(name="mcp_call", metadata={"external": True}),
        ]
        msg = [HumanMessage("你好")]
        assert select(t, tools, msg) == tools[:2]
        assert "edit" in await discover_tools.ainvoke({"query": "替换"})
        assert select(t, tools, msg) == tools[:3]
        assert select(t, tools, [HumanMessage("mcp")]) == tools
        assert measure(t, tools[:2], "系统", "", msg) > 0
    finally:
        current_turn.reset(token)


@pytest.mark.anyio
async def test_result_references_preserve_originals():
    t = Turn("a")
    token = current_turn.set(t)
    try:

        def pair(name, i, content):
            return [
                AIMessage(content="", tool_calls=[dict(name=name, id=i, args={"path": "a.py"})]),
                ToolMessage(content, tool_call_id=i),
            ]

        messages = (
            pair("read", "1", "old")
            + pair("write", "2", "done")
            + pair("grep", "3", "x" * 9000)
            + pair("grep", "4", "x" * 9000)
        )
        view = slim(t, messages)
        assert "随后已修改" in view[1].content and "相同结果" in view[5].content
        assert len(view[-1].content) < 2500 and len(messages[-1].content) == 9000
        assert await recall_result.ainvoke({"ref": "4", "offset": 6000}) == "x" * 3000
        assert not t.report().get("outputs")
    finally:
        current_turn.reset(token)


def test_category_counter(monkeypatch):
    from app.agent import prompt_view

    monkeypatch.setenv("AGENT_TOKEN_ENCODING", "fixture")
    monkeypatch.setattr(
        prompt_view, "_encoding", lambda name: SimpleNamespace(encode_ordinary=list)
    )
    turn = Turn("t")
    value = measure(
        turn, [], "abcXYZ", "XYZ", [HumanMessage("ask"), ToolMessage("out", tool_call_id="1")]
    )
    assert value == 12
    assert turn.context_usage[-1]["estimated"] == dict(
        system=3, summary=3, messages=3, results=3, tools=0
    )
