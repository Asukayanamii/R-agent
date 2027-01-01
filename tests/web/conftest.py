import pytest

from app import main
from app.common import config
from app.plugins.builtin import model
from benchmarks.turns import LocalModel


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SQLITE_PATH", str(tmp_path / "session.db"))
    monkeypatch.setattr(config, "STUB_ENABLED", False)
    monkeypatch.setattr(config, "PLUGINS_ENABLED", False)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)
    monkeypatch.setattr(model, "build_model", lambda *a, **kw: LocalModel())
    return main.app
