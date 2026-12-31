from langchain_core.messages import HumanMessage

from app.agent.policy import choose
from app.agent.turn import Turn
from app.plugins.presets.adaptive_router import Router


def test_history_and_manual(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_COST", "0")
    monkeypatch.setenv("AGENT_PRICES", '{"a":[1,0,5],"b":[1,0,2]}')
    turn = Turn("t", router=Router())
    turn.context_usage.append({})
    rows = [
        dict(
            task_id=str(i),
            status="error" if i < 8 else "done",
            spans=[dict(kind="model", name="a" if i < 8 else "b")],
        )
        for i in range(16)
    ]
    turn.route_outcomes = turn.router.outcomes(rows + rows)
    assert len(turn.route_outcomes["a"]) == 8

    def pick():
        return choose({"fast": "b"}, "a", turn, [HumanMessage(content="hi")], 500)

    assert pick() == "b"
    assert len(turn.context_usage[-1]["routes"]) == 2
    turn.route = "main"
    assert pick() == "a"
    turn.route = "auto"
    monkeypatch.setenv("AGENT_WINDOWS", '{"b":200}')
    assert pick() == "a"
