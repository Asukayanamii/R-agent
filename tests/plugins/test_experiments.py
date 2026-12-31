import pytest
from langchain_core.messages import AIMessage

from app.common.exceptions import InvalidInput

pytestmark = pytest.mark.anyio


async def test_only_synthetic_inputs():
    plugin = pytest.importorskip("app.plugins.presets.experiments")
    calls = []

    class Model:
        async def ainvoke(self, messages):
            calls.append(messages)
            return AIMessage(
                content='{"batch":"B","git":"A","reuse":"B","approval":"A"}',
                response_metadata={"finish_reason": "stop"},
                usage_metadata={"input_tokens": 20, "output_tokens": 20, "total_tokens": 40},
            )

    trials = plugin.Experiments(Model())
    result = await trials.run("example-rule", "private-path", None)
    assert result["candidate"]["passed"] == 4 and result["baseline"]["tokens"] == 40
    assert len(calls) == 2 and "private-path" not in str(calls)
    assert calls[0][1] == calls[1][1] and "example-rule" not in str(calls[0])
    assert "example-rule" in str(calls[1])
    assert plugin.score('{"approval":"A"}') is None
    assert plugin.score("[]") is None
    assert (
        trials.outcomes([{"files": [{"decision": "undo"}], "spans": [{"kind": "retry"}]}])[
            "reverted"
        ]
        == 1
    )
    with pytest.raises(InvalidInput):
        await trials.run("", "", None)


async def test_invalid_answer_cannot_score():
    plugin = pytest.importorskip("app.plugins.presets.experiments")

    class Model:
        async def ainvoke(self, messages):
            return AIMessage(content="{}", response_metadata={"finish_reason": "length"})

    with pytest.raises(InvalidInput):
        await plugin.Experiments(Model()).run("synthetic", "", None)


async def test_real_window(tmp_path):
    from app.agent.turn import Turn
    from app.plugins.builtin.store.runs import Runs

    trials = pytest.importorskip("app.plugins.presets.experiments").Experiments(None)
    store = Runs(str(tmp_path / "session.db"))
    store.services = lambda name: trials
    await store.open()
    try:
        for _ in range(5):
            await store.save(Turn("t", status="done", tokens=100))
        await store.set_guidance("t", "rule")
        for i, status in enumerate(["partial", "done", "error", "done", "limited"]):
            assert await store.guidance("t") == "rule"
            await store.save(Turn("t", task_id=str(i), status="pending", guidance="rule"))
            await store.save(Turn("t", task_id=str(i), status=status, guidance="rule", tokens=20))
        assert not await store.guidance("t")
        stats = trials.outcomes(await store.list("t"))
        assert stats["comparison"]["baseline"]["success"] == 5
        assert stats["comparison"]["candidate"] == dict(success=2, tokens=20)
        assert stats["rollbacks"] == 1
        await store.set_guidance("t", "rule")
        await store.save(Turn("t", guidance="rule", status="error"))
        assert await store.guidance("t") == "rule"
    finally:
        await store.db.close()


async def test_trace_rule_and_restore():
    from app.plugins.builtin.store.runs import Runs

    plugin = pytest.importorskip("app.plugins.presets.experiments")
    spans = [
        dict(kind="tool", name=name, ok=True, args="private")
        for name in ("read", "edit", "verify_changes")
    ]
    runs = [dict(task_id=str(i), spans=spans, status="done") for i in range(3)]
    assert plugin.candidate(runs[:2] + [runs[0]]) is None
    assert plugin.candidate([dict(runs[0], files=[dict(decision="undo")])] + runs) is None
    result = plugin.candidate(runs)
    assert result["tasks"] == 3 and "private" not in str(result)
    spans.append(dict(kind="tool", name="edit", ok=True))
    assert not plugin.candidate(runs)
    db = Runs(":memory:")
    await db.open()
    try:
        for advice in ("old", result["advice"], "old"):
            await db.set_guidance("t", advice)
        assert await db.prior_guidance("t") == result["advice"]
        assert await db.guidance("t") == "old"
        await db.delete("t")
        assert not await db.prior_guidance("t")
    finally:
        await db.db.close()


async def test_versions():
    from app.plugins.builtin.store.runs import Runs
    from app.web.service.chat_service import ChatService

    db = Runs(":memory:")
    await db.open()
    try:
        service = ChatService(
            None,
            None,
            None,
            None,
            runs=db,
            services={
                "policy_trials": pytest.importorskip("app.plugins.presets.experiments").Experiments(
                    None
                )
            }.get,
        )
        await db.record_trial("t", "rule", dict(version="a", baseline=2, candidate=3))
        assert not await db.trial_versions("x")
        assert await service.tune("t", True, expected="rule", version="a") == "rule"
        with pytest.raises(InvalidInput):
            await service.tune("t", True, expected="forged", version="a")
        await db.record_trial("t", "rule", dict(version="a", baseline=4, candidate=2))
        with pytest.raises(InvalidInput):
            await service.tune("t", True, expected="rule", version="a")
        await db.delete("t")
        assert not await db.trial_versions("t")
    finally:
        await db.db.close()
