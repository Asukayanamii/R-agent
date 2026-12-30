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


def test_alias_and_base(tmp_path):
    (tmp_path / "a.py").write_text(
        "from lib import api as local\nclass Child(Base): pass\ndef wrapper(): local()"
    )
    assert graph.impact(tmp_path, None, "api", 1)["edges"][0]["local"] == "local"
    assert graph.impact(tmp_path, None, "Base", 1)["edges"][0]["caller"] == "Child"
    (tmp_path / "a.test.ts").write_text("function check(){api()}")

    def reader(suffix, source):
        return [("call", 1, "check -> api")]

    assert graph.impact(tmp_path, None, "api", 1, reader)["related_tests"] == ["a.test.ts:1"]


@pytest.mark.anyio
async def test_symbols(tmp_path):
    class Client:
        async def request(self, method, params):
            assert method == "workspace/symbol"
            return [
                dict(
                    name="fn",
                    location=dict(uri=(folder / "file.py").as_uri(), range={"start": {"line": 1}}),
                )
                for folder in [tmp_path, tmp_path.parent]
            ]

    assert await graph.symbols(Client(), tmp_path, "fn") == ["file.py:2"]
