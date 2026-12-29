import os
from types import SimpleNamespace

import pytest

from app.plugins.builtin.model.profile import development


@pytest.mark.parametrize(
    "endpoint,env,frozen,enabled",
    [
        ("https://api.deepseek.com", (), False, True),
        ("https://api.deepseek.com/v1/", (), False, True),
        ("https://api.deepseek.com.example.org", (), False, False),
        ("https://api.deepseek.com", ("LLM_BASE_URL",), False, False),
        ("https://api.deepseek.com", ("LLM_API_KEY",), False, False),
        ("https://api.deepseek.com", (), True, False),
    ],
)
def test_profile_boundary(tmp_path, endpoint, env, frozen, enabled):
    path = tmp_path / ".env"
    path.write_text(
        f"R_AGENT_DEV_BASE_URL={endpoint}\nR_AGENT_DEV_API_KEY=fake-credential\nR_AGENT_DEV_MODEL=demo\n"
    )
    cfg = SimpleNamespace(APP_ENV=path, FROZEN=frozen, ENVIRONMENT_KEYS=frozenset(env))
    before = os.getenv("LLM_API_KEY")
    assert bool(development(cfg)) is enabled
    assert os.getenv("LLM_API_KEY") == before
    path.write_text("R_AGENT_DEV_API_KEY=fake-credential")
    assert development(cfg) is None


def test_no_presets_installed(tmp_path):
    """从一份不含预置插件的干净源码副本启动，覆盖导入、装配、执行和存储。"""
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    shutil.copytree(
        root / "app",
        tmp_path / "app",
        ignore=shutil.ignore_patterns("presets", "__pycache__", ".env"),
    )
    shutil.copyfile(root / "requirements.txt", tmp_path / "requirements.txt")
    (tmp_path / "benchmarks").mkdir()
    (tmp_path / "benchmarks" / "__init__.py").touch()
    shutil.copyfile(root / "benchmarks" / "turns.py", tmp_path / "benchmarks" / "turns.py")
    env = {
        **os.environ,
        "LLM_API_KEY": "",
        "SQLITE_PATH": str(tmp_path / "isolated.db"),
        "R_AGENT_DISABLE_PRESETS": "",
        "AGENT_STUB": "0",
        "AGENT_GITHUB": "0",
        "PLUGINS_ENABLED": "0",
        "PLUGIN_WATCH": "0",
    }
    program = """
import sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from fastapi.testclient import TestClient
from app import main
from app.container import get_context
from app.plugins.builtin import model
from benchmarks.turns import LocalModel
assert Path(main.__file__).resolve().is_relative_to(Path.cwd())
main._configure_logging=lambda:None
model.build_model=lambda *a,**kw:LocalModel()
with TestClient(main.app) as client:
    assert get_context().get('context_projector') is None
    session={'thread_id':'no-presets'}
    assert client.put('/chat/workspace',json={**session,'path':str(Path.cwd())}).json()['code']==0
    response=client.post('/chat/stream',json={**session,'message':'plain'})
    assert 'message_end' in response.text
    history=client.get('/chat/history',params={**session,'limit':10}).json()['data']
    assert [m['role'] for m in history['messages']]==['user','assistant']
    assert client.get('/chat/tasks',params={'workspace':str(Path.cwd())}).json()['code']==0
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", program],
        cwd=tmp_path,
        env=env,
        timeout=60,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert result.returncode == 0, result.stderr.decode("utf8", "replace")[-800:]
