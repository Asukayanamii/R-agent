from benchmarks.pipeline import summarize


def test_percentiles():
    assert summarize([dict(ms=i) for i in range(1, 21)])["ms"] == dict(p50=10, p95=19)
    assert summarize([{}, dict(ms=3)])["ms"]["p50"] == 0
