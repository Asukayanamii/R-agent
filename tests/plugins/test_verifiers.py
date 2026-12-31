import pytest
from langchain_core.tools import ToolException

from app.plugins.presets.verifiers import Verifiers


@pytest.mark.anyio
async def test_baseline(tmp_path, monkeypatch):
    monkeypatch.delenv("R_AGENT_VERIFY_COMMANDS", raising=False)
    v = Verifiers()
    for name in ("go.mod", "pom.xml", "build.gradle"):
        (tmp_path / name).touch()
    assert len(v.commands(tmp_path, [["cargo", "test"]])) == 5

    class Runner:
        data = ["FAILED one", "FAILED two"]

        async def check(self, *args):
            return dict(code=1, output=self.data.pop(0))

    await v.compare(Runner(), tmp_path, "t", "baseline", "")
    with pytest.raises(ToolException):
        await v.compare(Runner(), tmp_path, "u", "compare", "")
    diff = await v.compare(Runner(), tmp_path, "t", "compare", "")
    assert diff["new"] == ["two"] and diff["resolved"] == ["one"]
