import pytest


@pytest.mark.anyio
async def test_memory_quality():
    pytest.importorskip("app.plugins.presets.memory_search")
    pytest.importorskip("app.plugins.presets.context_manager")
    from benchmarks.memory import measure

    data = await measure()
    assert data["before"] == data["after"] == {"top1": 8, "top3": 8}
    assert data["missing_codes"] == 0 and data["exact_reads"] == 8
    assert data["estimated_after"] < data["estimated_before"]
    assert data["usage"] == {}
