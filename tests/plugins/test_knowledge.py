import pytest

from app.agent.runtime import current_workspace


def test_knowledge_refresh(tmp_path):
    search = pytest.importorskip("app.plugins.presets.knowledge").search
    root = tmp_path / "app"
    root.mkdir()
    token = current_workspace.set(root)
    try:
        source = root / "endpoint.py"
        source.write_text('@router.get("/demo")\ndef example(): pass\n')
        (root / "AGENTS.md").write_text("# 项目约定\n- 固定顺序", encoding="utf8")
        (root / "package.json").write_text('{"scripts":{"build":"sensitive text"}}')
        (root / "data").mkdir()
        (root / "data" / "private.py").write_text("def private(): pass")

        def read(q="", category=""):
            return search(root, str(tmp_path / "index.db"), None, q, category, 20)

        data = read()
        assert data["stats"]["updated"] == 3
        assert "sensitive text" not in str(data) and "private" not in str(data)
        assert read("固定顺序")["items"][0]["source"] == "AGENTS.md:2"
        assert read("DEMO", "api")["items"][0]["text"] == "GET /demo"
        assert read("example")["stats"]["updated"] == 0
        source.write_text("def replacement(): pass\n")
        assert not read("example")["items"]
        source.unlink()
        assert not read("replacement")["items"]
    finally:
        current_workspace.reset(token)


def test_syntax():
    syntax = pytest.importorskip("app.plugins.presets.syntax")
    pytest.importorskip("tree_sitter_typescript")
    rows = list(
        syntax.symbols(
            ".ts", b"import {foo} from './mod';\nexport function run() { return foo(); }"
        )
    )
    assert ("symbol", 2, "run") in rows
    assert ("call", 2, "run -> foo") in rows
    assert ("dependency", 1, "./mod") in rows
