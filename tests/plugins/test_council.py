import pytest
from langchain_core.messages import AIMessage

from app.plugins.presets.council import Question, debate


@pytest.mark.anyio
async def test_independent():
    class Model:
        model_name = "test"

        def __init__(self):
            self.calls = []

        async def ainvoke(self, messages, **kwargs):
            self.calls.append(str(messages))
            return AIMessage(
                content="answer" + str(len(self.calls)), response_metadata={"finish_reason": "stop"}
            )

    with pytest.raises(ValueError):
        Question(topic="test", roles=["a", " a"])
    m = Model()
    r = await debate(m, "synthetic", None, Question(topic="test", roles=["a", "b"]))
    assert "answer1" not in m.calls[1] and "answer2" in m.calls[2]
    assert "answer1" in m.calls[3] and "answer4" in m.calls[4]
    assert r["decision"] == "answer5"
