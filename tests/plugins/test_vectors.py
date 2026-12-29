import pytest


def test_optional_vectors():
    rank = pytest.importorskip("app.plugins.presets.memory_search").rank
    vectors = pytest.importorskip("app.plugins.presets.memory_vectors").Vectors()
    rows = [("a", "localisation", ""), ("b", "xyzw", "")]
    assert not rank(rows, "localization", [])
    hits = rank(rows, "localization", [], vectors)
    assert len(hits) == 1 and hits[0]["ref"] == "a" and 0 < hits[0]["cosine"] <= 1
    assert not rank(rows, "", [], vectors)

    class Broken:
        def similarities(self, *args):
            raise RuntimeError()

    assert rank(rows, "xyzw", [], Broken()) == rank(rows, "xyzw", [])


@pytest.mark.anyio
async def test_quality_with_vectors():
    for name in ("context_manager", "memory_vectors", "memory_search"):
        pytest.importorskip("app.plugins.presets." + name)
    from benchmarks.memory import measure

    result = await measure(vectors=True)
    assert result["before"]["top1"] == result["after"]["top1"] == 8
