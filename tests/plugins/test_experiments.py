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
