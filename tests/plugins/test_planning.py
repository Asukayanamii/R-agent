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


@pytest.mark.anyio
async def test_manual_schedule():
    inputs = [[], [], [], [3]]
    scopes = [["SRC"], ["src\\lib"], ["src/lib/test.py"], ["docs"]]
    result = []

    class Development:
        async def create(self, root, goal, *, local, plan):
            assert local
            result.append(plan)
            return {"id": goal}

    await planner.Planner().create(Development(), ".", list("abcd"), inputs, scopes, "")
    assert [p["depends"] for p in result] == [[], ["a"], ["b"], ["c"]]
    assert result[2]["overlaps"] == [1, 2]
    assert inputs == [[], [], [], [3]]
    assert planner.prepare(3, [], [["a/b"], ["a/bb"], ["a"]])[0] == [[], [], [1, 2]]
    assert planner.prepare(3, [], [[], [], []])[0] == [[], [], []]


@pytest.mark.anyio
async def test_team_roles():
    calls = []

    class Dev:
        async def create(self, root, goal, *, local, plan):
            calls.append(plan)
            return {"id": goal}

    create = planner.Planner().create
    args = (Dev(), ".", ["one", "two"], [[], [1]], [], "verify")
    with pytest.raises(InvalidInput):
        await create(*args, roles=["developer", "bad"])
    assert not calls
    await create(*args, roles=["developer", "tester"])
    assert calls[0]["team"] == calls[1]["team"] and calls[1]["role"] == "tester"
