import pytest

planner = pytest.importorskip("app.plugins.presets.team_planner")
from app.common.exceptions import InvalidInput


def test_order():
    def task(name, path):
        return planner.Assignment(role="developer", goal=name, depends=[], paths=[path])

    draft = planner.Plan(
        tasks=[task("first", "src"), task("next", "src/a"), task("last", "tests")], contract="check"
    )
    assert draft.preview()["depends"] == [[], [1], []]
    draft.tasks[0].depends = [2]
    with pytest.raises(InvalidInput):
        draft.preview()


def test_repair_boundary():
    from benchmarks.acceptance import validate

    assert validate("a+b")
    assert not validate("a-b")
    assert not validate("some_call(a,b)")
    assert not validate("a+b+c")
