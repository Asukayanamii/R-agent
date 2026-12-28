import json
import subprocess
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent import policy
from app.agent.runtime import current_workspace
from app.agent.turn import Turn
from app.kernel import Context
from app.plugins.builtin import project
from benchmarks.turns import LocalModel, setup

pytestmark = pytest.mark.anyio


@pytest.fixture
async def ctx(tmp_path):
    token = current_workspace.set(tmp_path)
    root = Context()
    try:
        yield root
    finally:
        current_workspace.reset(token)
        await root.fiber.dispose()


async def test_project_map_updates_and_respects_exclusions(ctx, tmp_path):
    src = tmp_path / "app.py"
    src.write_text("import sys\ndef query(): return 10\n", encoding="utf8")
    (tmp_path / "test_app.py").write_text("assert query() == 10\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "secret.py").write_text("def query(): return 42")
    q = {"symbol": "query"}
    info = json.loads(await project.explore_code.ainvoke(q))
    assert info["definitions"] == ["app.py:2-2 query"]
    assert info["related_tests"] == ["test_app.py:1"]
    assert info["imports"] == ["sys"]
    src.write_text("def other(): pass")
    assert not json.loads(await project.get_symbol.ainvoke(q))["definitions"]


async def test_grep_prefilter_matches_original_and_honors_sandbox(ctx, tmp_path, monkeypatch):
    from app.agent.tools.grep import grep_text

    for i in range(40):
        (tmp_path / f"example-{i}.txt").write_text("test needle" if i % 2 else "other")
    (tmp_path / ".env").write_text("needle")
    monkeypatch.setenv("AGENT_GREP_RG", "0")
    expected = await grep_text("needle")
    assert ".env" not in expected and "example-1.txt" in expected
    monkeypatch.setenv("AGENT_GREP_RG", "1")
    assert await grep_text("needle") == expected


async def test_worktree_and_git_summary(ctx, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=test@example.org",
                "-c",
                "user.name=Test",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            env=project.local_git_env(),
        )

    git("init")
    (repo / "hello.py").write_text("pass")
    git("add", "hello.py")
    git("commit", "-m", "test")
    (repo / "hello.py").write_text("uncommitted")
    data = await project.inspect_repo(repo)
    assert "hello.py" in data["unstaged"]
    branch = Path(await project.create_worktree(repo))
    assert (branch / "hello.py").read_text() == "pass"
    assert (repo / "hello.py").read_text() == "uncommitted"


async def test_routing_and_repeats():
    turn = Turn("x")
    routes = {"fast": "fast", "deep": "deep"}
    for message, expected in [("查找定义", "fast"), ("重构调用链", "deep"), ("继续", "main")]:
        assert policy.choose(routes, "main", turn, [HumanMessage(content=message)]) == expected
    for i in range(policy.MAX_REPEAT):
        stop = policy.repeated(turn, [dict(id=str(i), name="a", args={"x": 1})])
        assert stop == (i == policy.MAX_REPEAT - 1)


async def test_limit_finishes_without_dangling_calls(ctx, tmp_path, monkeypatch):
    service = await setup(ctx, tmp_path)
    await service.set_workspace("t", str(tmp_path))
    monkeypatch.setattr(policy, "MAX_CALLS", 1)
    frames = [e async for e in service.stream("t", "tool")]
    assert "预算" in frames[-2].data.text
    assert (await service.runs.list("t"))[0]["status"] == "limited"
    assert await service._runner.inspect_state("t", str(tmp_path)) == ([], False)
    assert [e async for e in service.stream("t", "next")]


async def test_team_approval_and_usage(ctx, tmp_path, monkeypatch):
    service = await setup(ctx, tmp_path)
    await ctx.plugin(project.plugin)
    await service.set_workspace("t", str(tmp_path))

    async def invoke(self, messages, **kwargs):
        calls = []
        if messages[-1].content == "team":
            calls = [
                {
                    "id": "req",
                    "name": "review_team",
                    "args": {"material": "example", "roles": ["correctness", "tests"]},
                }
            ]
        answer = AIMessage(
            content="" if calls else "review",
            tool_calls=calls,
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        return ChatResult(generations=[ChatGeneration(message=answer)])

    monkeypatch.setattr(LocalModel, "_agenerate", invoke)
    assert "interrupt" in [e.type async for e in service.stream("t", "team")]
    frames = [e async for e in service.resume("t", "确认")]
    assert [e.type for e in frames] == ["tool_start", "tool_end", "message_end"]
    assert frames[1].data.ok and "[tests]" in frames[1].data.result
    assert frames[-1].data.usage.input_tokens == 30
    report = (await service.runs.list("t"))[0]
    assert sum(s["kind"] == "review" for s in report["spans"]) == 2


async def test_evaluation_opt_in_and_revert(ctx, tmp_path):
    service = await setup(ctx, tmp_path)
    await service.set_workspace("t", str(tmp_path))
    turn = Turn("t", status="done", repeats=1)
    await service.runs.save(turn)
    assert not await service.runs.guidance("t")
    advice = await service.tune("t", True)
    assert advice and await service.runs.guidance("t") == advice
    from app.agent.skills import find_skill
    from app.common.exceptions import InvalidInput

    saved = await service.export_skill("t")
    assert find_skill(tmp_path, saved["name"]).manual_only
    assert advice in (tmp_path / saved["path"]).read_text(encoding="utf8")
    with pytest.raises(InvalidInput):
        await service.export_skill("t")
    await service.tune("t", False)
    assert not await service.runs.guidance("t")
    await service.tune("t", True)
    for status in ["limited", "error", "limited"]:
        await service.runs.save(Turn("t", status=status, guidance=advice))
    assert not await service.runs.guidance("t")
    assert (await service.runs.list("t"))[0]["guidance_disabled"]


async def test_durable_symbols(ctx, tmp_path):
    from app.plugins.builtin.project.index import explore, parse_file

    src = tmp_path / "module.py"
    src.write_text("def select(): return 1\ndef run(): return select()\n")
    db = str(tmp_path / "index.db")
    first = explore(tmp_path, "select", db_path=db)
    assert first["callers"] == ["module.py:2 run"]
    parse_file.cache_clear()
    assert explore(tmp_path, "run", db_path=db)["callees"] == ["module.py:2 select"]
    assert parse_file.cache_info().misses == 0
    src.write_text("def other(): pass")
    assert explore(tmp_path, "select", db_path=db)["definitions"] == []
    src.unlink()
    assert explore(tmp_path, "other", db_path=db)["removed"] == 1
