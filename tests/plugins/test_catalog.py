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
        row = next(r for r in m.rows() if r.get("catalog") == "demo")
        assert (
            row["changed"]
            and row["previous_revision"] == package.revision
            and row["state"] == "待复核"
        )
        rev = LookupPackage.read(path).revision
        await m.package("demo", rev, False)
        assert not next(r for r in m.rows() if r.get("catalog") == "demo")["changed"]
        await m.package("demo", rev, True)
        await m.package("demo", rev, False)
        assert not ctx.tools.get("catalog_demo")
    finally:
        await ctx.fiber.dispose()
        await db.db.close()


async def test_remote_package(tmp_path, monkeypatch):
    import hashlib
    import io

    from app.plugins import catalog_remote as remote

    pytest.importorskip("app.plugins.presets.catalog")
    data = b'[{"api":"lookup:v1","name":"reference","version":"1.0.0","title":"Docs","permission":"read:entries","entries":{"k":"hello"}}]'
    digest = hashlib.sha256(data).hexdigest()
    url = "https://example.invalid/manifest.json"

    class Response(io.BytesIO):
        status = 200

        def getheader(self, key, default):
            return default

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "example.invalid"

        def request(self, method, path, headers):
            assert method == "GET" and path == "/manifest.json"

        def getresponse(self):
            return Response(data)

        def close(self):
            pass

    monkeypatch.setattr(remote.http.client, "HTTPSConnection", Connection)
    for source, pin in [
        (url, "0" * 64),
        (url.replace("https", "http"), digest),
        (url + "?test", digest),
    ]:
        with pytest.raises(ValueError):
            remote.download(source, pin)
    monkeypatch.setenv("R_AGENT_CATALOG_DIR", str(tmp_path))
    monkeypatch.setenv("R_AGENT_CATALOG_URL", url)
    monkeypatch.setenv("R_AGENT_CATALOG_SHA256", digest)
    monkeypatch.setenv("R_AGENT_DISABLE_PRESETS", "")
    ctx = Context()
    db = Runs(":memory:")
    await db.open()
    try:
        ctx.provide("runs", db)
        await ctx.plugin(toolbox.plugin)
        await preset_loader.install(ctx)
        manager = ctx.get("preset_manager")
        row = next(r for r in manager.rows() if r.get("catalog") == "reference")
        assert row["source"] == "example.invalid" and not ctx.tools.get("catalog_reference")
        await manager.package("reference", row["revision"], True)
        lookup = ctx.tools.get("catalog_reference")
        assert await lookup.ainvoke({"key": "k"}) == "hello"
        assert await lookup.ainvoke({"key": "../x"}) == "无匹配条目"
        monkeypatch.setenv("R_AGENT_CATALOG_SHA256", "0" * 64)
        await manager.change("catalog", "reload")
        assert not ctx.tools.get("catalog_reference")
        assert any(r.get("catalog") == "release_checklist" for r in manager.rows())
    finally:
        await ctx.fiber.dispose()
        await db.db.close()
