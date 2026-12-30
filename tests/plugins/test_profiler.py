import pytest


def test_overlapping_phases():
    profiler = pytest.importorskip("app.plugins.presets.profiler").Profiler()
    spans = [
        dict(kind=k, start_ms=t, duration_ms=10)
        for k, t in [("model", 0), ("tool", 6), ("tool", 10)]
    ]
    row = profiler.summarize(dict(duration_ms=25, spans=spans))
    assert row["phases_ms"]["tool"] == 14 and row["other_ms"] == 5
    assert row["first_text_ms"] is None


def test_context_threshold():
    pytest.importorskip("app.plugins.presets.context_manager")
    from benchmarks.context import regressions

    assert regressions({"x": 13, "y": 14}, {"x": 10, "y": 10}, 0.3) == ["y"]
