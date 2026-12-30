from types import SimpleNamespace

import pytest

pytest.importorskip("app.plugins.presets.automation")
pytest.importorskip("app.plugins.presets.team_planner")
from benchmarks import suite


@pytest.mark.anyio
async def test_regression_reporting(monkeypatch):
    async def broken(root, model):
        raise ValueError("sensitive")

    async def ok(root, model):
        assert root.is_dir()
        await model.ainvoke("hi")

    async def invoke(text):
        return SimpleNamespace(usage_metadata={"total_tokens": 8})

    monkeypatch.setattr(suite, "CASES", dict(a=broken, b=ok))
    report = await suite.run(SimpleNamespace(ainvoke=invoke), [dict(case="a", ok=True)])
    assert report["regressions"] == ["a"] and report["success_rate"] == 0.5
    assert "sensitive" not in str(report) and report["cases"][1]["tokens"] == 8
