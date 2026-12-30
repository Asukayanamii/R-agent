from langchain_core.messages import AIMessage

from app.plugins.builtin.store.replay import ReplayCodec


def test_exact_bytes():
    codec = ReplayCodec(limit=100000)

    def encode(letter):
        return codec.dumps_typed(
            [AIMessage(content=letter * 70000, additional_kwargs={"nested": [1]})]
        )

    a, b = encode("a"), encode("b")
    codec.loads_typed(a)[0].additional_kwargs["nested"].append(2)
    assert codec.loads_typed(a)[0].additional_kwargs == {"nested": [1]}
    assert codec.loads_typed(b)[0].content[0] == "b"
    assert codec.size <= 100000 and len(codec.cache) == 1
    codec.clear()
    assert not codec.cache
