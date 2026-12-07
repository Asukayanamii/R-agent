"""grep / find 工具在工作线程中执行且保留工作区相对路径语义。"""

import pytest

from app.agent import sandbox
from app.agent.runtime import current_workspace
from app.agent.tools.find import find
from app.agent.tools.grep import grep

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_memory", {})
    monkeypatch.setattr(sandbox, "_global", sandbox._Grant())
    token = current_workspace.set(tmp_path)
    yield tmp_path
    current_workspace.reset(token)


async def test_grep_and_find_run_in_thread_with_workspace_context(tmp_path):
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "alpha.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")
    (sub / "beta.txt").write_text("skip me\n", encoding="utf-8")

    found = await find.ainvoke({"pattern": "*.py", "path": "."})
    assert "pkg/alpha.py" in found
    assert "beta.txt" not in found

    hits = await grep.ainvoke({"pattern": "hello", "path": ".", "after": 1})
    assert "pkg/alpha.py:1: def hello():" in hits
    assert "pkg/alpha.py:2- return 'world'" in hits
