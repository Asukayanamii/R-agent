import pytest

from app.common.exceptions import InvalidInput
from app.kernel import Context
from app.plugins import preset_loader
from app.plugins.builtin import toolbox
from app.plugins.builtin.store.runs import Runs
from app.plugins.sdk import LookupPackage

pytestmark = pytest.mark.anyio


async def test_local_catalog(tmp_path, monkeypatch):
    pytest.importorskip("app.plugins.presets.catalog")
    monkeypatch.setenv("R_AGENT_CATALOG_DIR", str(tmp_path))
    monkeypatch.setenv("R_AGENT_DISABLE_PRESETS", "")
    package = LookupPackage(
        api="lookup:v1",
        name="demo",
        title="Demo",
        version="1.0.0",
        permission="read:entries",
        entries={"k": "v"},
    )
    path = tmp_path / "demo.json"
    path.write_text(package.model_dump_json())
    with pytest.raises(ValueError):
        LookupPackage.model_validate(dict(package.model_dump(), permission="execute"))
    with pytest.raises(ValueError):
        LookupPackage.model_validate(dict(package.model_dump(), api="lookup:v2"))
    ctx = Context()
    db = Runs(":memory:")
    await db.open()
    try:
        ctx.provide("runs", db)
        await ctx.plugin(toolbox.plugin)
        await preset_loader.install(ctx)
        m = ctx.get("preset_manager")
        assert not ctx.tools.get("catalog_demo")
        with pytest.raises(InvalidInput):
            await m.package("demo", "wrong", True)
        await m.package("demo", package.revision, True)
        assert await ctx.tools.get("catalog_demo").ainvoke(dict(key="k")) == "v"
        await m.change("catalog", "disable")
        assert not ctx.tools.get("catalog_demo")
        await m.change("catalog", "enable")
        assert ctx.tools.get("catalog_demo")
        path.write_text(package.model_dump_json().replace("1.0.0", "1.0.1"))
        await m.change("catalog", "reload")
        assert not ctx.tools.get("catalog_demo")
        rev = LookupPackage.read(path).revision
        await m.package("demo", rev, True)
        await m.package("demo", rev, False)
        assert not ctx.tools.get("catalog_demo")
    finally:
        await ctx.fiber.dispose()
        await db.db.close()
