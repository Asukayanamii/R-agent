import json

import pytest

from app.common.exceptions import InvalidInput
from app.plugins.builtin import execution as e


def test_grant(tmp_path, monkeypatch):
    item = dict(root=str(tmp_path), expires=4102444800, tools=["read"])
    monkeypatch.setenv("R_AGENT_STDIO_GRANTS", json.dumps({"demo": item}))
    e.grant("demo", tmp_path, "read")
    for root, tool in [(tmp_path, "write"), (tmp_path.parent, "read")]:
        with pytest.raises(InvalidInput):
            e.grant("demo", root, tool)
    monkeypatch.setenv("R_AGENT_STDIO_GRANTS", "{}")
    with pytest.raises(InvalidInput):
        e.grant("demo", tmp_path)


@pytest.mark.anyio
async def test_isolated(tmp_path, monkeypatch):
    (tmp_path / "src.py").write_text("demo")
    (tmp_path / ".env").write_text("private")
    policy = e.Execution()
    policy.mode = "container"
    policy.image = "demo@sha256:" + "a" * 64
    calls = []

    async def run(path, args, timeout):
        assert path != tmp_path and (path / "src.py").exists() and not (path / ".env").exists()
        calls.append(args)

    monkeypatch.setattr(e.shutil, "which", lambda k: None)
    with pytest.raises(InvalidInput):
        await policy.check(run, tmp_path, ["python", "-V"])
    monkeypatch.setattr(e.shutil, "which", lambda k: "docker")
    await policy.check(run, tmp_path, ["python", "-V"])
    assert len(calls) == 1 and "--network=none" in calls[0] and "--pull=never" in calls[0]
