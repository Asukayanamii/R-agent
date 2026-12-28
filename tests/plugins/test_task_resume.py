import pytest
from langchain_core.tools import tool
from langgraph.types import interrupt

from app.agent import policy
from app.kernel import Context
from app.plugins.builtin import project
from benchmarks.turns import AIMessage, ChatGeneration, ChatResult, LocalModel, setup

pytestmark = pytest.mark.anyio


@tool
async def choice() -> str:
    """Pick an option."""
    return interrupt({"prompt": "pick", "options": ["A", "B"]})


def script(monkeypatch, calls):
    async def generate(self, messages, **kwargs):
        if messages[-1].content == "offline":
            raise RuntimeError("offline")
        batch = calls if messages[-1].type == "human" else []
        msg = AIMessage(
            content="" if batch else "ok",
            tool_calls=batch,
            usage_metadata=dict(input_tokens=10, output_tokens=5, total_tokens=15),
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])

    monkeypatch.setattr(LocalModel, "_agenerate", generate)


async def test_resume_after_restart_keeps_effects_and_budget(tmp_path, monkeypatch):
    file = tmp_path / "a.txt"
    file.write_text("alpha")
    monkeypatch.setenv("AGENT_FILE_HISTORY", "1")
    monkeypatch.setattr(policy, "MAX_CALLS", 1)
    script(
        monkeypatch,
        [
            dict(
                id="a",
                name="edit",
                args=dict(path="a.txt", old_string="alpha", new_string="alpha+"),
            ),
            dict(id="b", name="choice", args={}),
            dict(id="c", name="choice", args={}),
        ],
    )
    for phase in range(3):
        ctx = Context()
        try:
            svc = await setup(ctx, tmp_path)
            ctx.tools.register(choice)
            if not phase:
                await svc.set_workspace("t", str(tmp_path))
                events = [e.type async for e in svc.stream("t", "go", "deep")]
            else:
                events = [e.type async for e in svc.resume("t", "A")]
            assert ("interrupt" in events) == (phase < 2)
            assert file.read_text() == "alpha+"
            if phase == 2:
                runs = await svc.runs.list("t")
                assert len({r["task_id"] for r in runs}) == 1
                assert all(r["route"] == "deep" and r["task_calls"] == 1 for r in runs)
                assert runs[0]["status"] == "limited" and runs[0]["task_tokens"] == 15
                assert sum(len(r.get("files", [])) for r in runs) == 1
                await svc.decide("t", runs[-1]["id"], None, "undo")
                assert file.read_text() == "alpha"
        finally:
            await ctx.fiber.dispose()


async def test_review_failure(tmp_path, monkeypatch):
    script(
        monkeypatch,
        [
            dict(
                id="a",
                name="review_team",
                args=dict(material="offline", roles=["tests", "correctness"]),
            )
        ],
    )
    ctx = Context()
    try:
        svc = await setup(ctx, tmp_path)
        await ctx.plugin(project.plugin)
        await svc.set_workspace("t", str(tmp_path))
        assert "interrupt" in [e.type async for e in svc.stream("t", "review")]
        events = [e async for e in svc.resume("t", "确认")]
        reports = await svc.runs.list("t")
        assert reports[0]["status"] == "partial"
        assert not any(e.data.ok for e in events if e.type == "tool_end")
        assert (await svc.history("t")).messages[-1].tool_calls[0].state == "failed"
    finally:
        await ctx.fiber.dispose()
