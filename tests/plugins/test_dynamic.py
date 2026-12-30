import pytest
from langchain_core.tools import ToolException

from app.agent.turn import Turn
from app.plugins.presets.task_planner import change


def test_replan():
    turn = Turn("a")
    p = turn.work_plan
    for prior in ([], [1]):
        change(p, "add", 0, "build", "pass", prior, "")
    with pytest.raises(ToolException):
        change(p, "complete", 2, "", "", [], "ok")
    change(p, "complete", 1, "", "", [], "tests")
    change(p, "block", 2, "", "", [], "stuck")
    for n in range(3):
        change(p, "replan", 2, str(n), "pass", [1], "changed")
    with pytest.raises(ToolException):
        change(p, "replan", 2, "again", "pass", [], "changed")
    change(p, "complete", 2, "", "", [], "ok")
    assert turn.report()["work_plan"]["steps"][1]["state"] == "done"
    assert not Turn("a").work_plan["steps"]
