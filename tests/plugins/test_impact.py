import pytest

from app.plugins.presets import impact_graph as graph


def test_incremental_calls(tmp_path, monkeypatch):
    db = tmp_path / "idx.db"
    (tmp_path / "core.py").write_text("def core(): return wrapper()")
    (tmp_path / "adapter.py").write_text("def wrapper(): return core()")
    tests = tmp_path / "test_calls.py"
    tests.write_text("def test_it(): wrapper()")

    def query(depth=4):
        return graph.impact(tmp_path, db, "core", depth)

    data = query()
    assert len(data["edges"]) == 3
    assert data["related_tests"] == ["test_calls.py:1"]
    assert query(1)["related_tests"] == []
    assert query()["stats"]["reparsed"] == 0
    tests.write_text("def core(): return 2")
    after = query()
    assert after["stats"]["reparsed"] == 1
    assert after["edges"][0]["ambiguous"] and not after["related_tests"]
    monkeypatch.setattr(graph, "MAX_EDGES", 1)
    assert query()["stats"]["truncated"]
    with pytest.raises(ValueError):
        graph.impact(tmp_path, db, "../x", 3)
