from types import SimpleNamespace

import pytest

from benchmarks.patches import assess, check


@pytest.mark.anyio
async def test_hidden(tmp_path):
    class Model:
        calls = 0

        async def ainvoke(self, prompt):
            self.calls += 1
            assert "255" not in prompt
            return SimpleNamespace(
                content='{"../file":"bad"}'
                if self.calls == 1
                else '{"total.py":"def total(x,y): return x*y+2"}',
                usage_metadata={"total_tokens": 10},
            )

    assert (await assess(Model(), 0, tmp_path))["scope_errors"] == 1
    assert "x*y" in (tmp_path / "total.py").read_text()


@pytest.mark.parametrize("value", ["print(x)", "x**y", "x.y", "x or y", "True"])
def test_reject(value):
    files = {"a.py": "def a(x,y): return " + value}
    assert check(files, files, {"a": lambda x, y: 0}) != "pass"
