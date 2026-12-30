from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from app.agent.turn import Turn

Policy = pytest.importorskip("app.plugins.presets.context_budget").InputPolicy


def test_reversible_budget(monkeypatch):
    monkeypatch.setenv("R_AGENT_RESULT_TOKENS", "1")
    t = Turn("x", inventory={"recall_result": "read"})
    t.restored.add("a")
    old = [ToolMessage("x" * 2000, tool_call_id=k) for k in "abc"]
    t.outputs["b"] = "original"
    old[2].status = "error"
    tail = ToolMessage("z" * 4000, tool_call_id="d")
    tools = [SimpleNamespace(name=k) for k in "zab"]
    ordered, view, count = Policy().prepare(t, tools, [*old, HumanMessage("goal"), tail], 12000)
    assert count == 1 and t.outputs["b"] == "original" and len(view[1].content) < 512
    assert view[0] is old[0] and view[2] is old[2] and view[-1] is tail
    assert [x.name for x in ordered] == list("abz")
    assert Policy().prepare(t, tools, [tail], 10000)[2] == 0


def test_actual_usage():
    report = Turn("t", status="done").report()
    report.update(spans=[dict(kind="model", input_tokens=50, cached_tokens=10)], task_cost=None)
    row = Policy().metrics(report)
    assert row["hit_ratio"] == 0.2 and row["success_cost"] is None
