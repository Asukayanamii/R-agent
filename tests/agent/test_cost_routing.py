from langchain_core.messages import AIMessage, HumanMessage

from app.agent.policy import account, choose, guard
from app.agent.turn import Turn


def test_windows_errors_and_observations(monkeypatch):
    routes = {"fast": "f", "deep": "d"}
    t = Turn("t")
    messages = [HumanMessage("查找文件")]
    monkeypatch.setenv("AGENT_WINDOWS", '{"f":1000}')
    assert choose(routes, "m", t, messages, 900) == "m"
    t.tool_errors = 2
    assert choose(routes, "m", t, messages) == "d"
    t.performance = {"d": [(False, 2000, 0)] * 4}
    assert choose(routes, "m", t, messages) == "m"
    t.route = "fast"
    assert choose(routes, "m", t, messages) == "f"
    assert guard(t, "f", 900)


def test_cost_across_resume(monkeypatch):
    monkeypatch.setenv("AGENT_PRICES", '{"f":[1,0,1],"m":[10,1,20]}')
    monkeypatch.setenv("AGENT_MAX_COST", "0.002")
    t = Turn("t")
    assert choose({"fast": "f"}, "m", t, [HumanMessage("继续")], 100) == "f"
    account(
        t,
        "f",
        AIMessage(
            "ok", usage_metadata=dict(input_tokens=1400, output_tokens=200, total_tokens=1600)
        ),
    )
    t2 = Turn("t")
    t2.restore(t.continuation())
    assert t2.spent == 0.0016 and guard(t2, "f", 100)
    assert "报价" in guard(t2, "unknown", 100)
