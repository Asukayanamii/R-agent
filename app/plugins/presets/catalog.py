"""随包和本地只读目录。已批准版本按内容指纹固定。"""

import logging
import os
from pathlib import Path

from app.common.exceptions import InvalidInput
from app.plugins.sdk import LookupPackage


def packages():
    yield LookupPackage(
        api="lookup:v1",
        name="release_checklist",
        version="1.0.0",
        title="发布前检查表",
        permission="read:entries",
        entries={
            "验证": "检查单元测试、集成测试及变更范围。",
            "回退": "核实旧版本可用，记录数据库兼容范围和回退步骤。",
        },
    )
    folder = os.getenv("R_AGENT_CATALOG_DIR")
    if not folder:
        return
    root = Path(folder).expanduser()
    if not root.is_absolute() or not root.is_dir():
        return
    for path in sorted(root.glob("*.json"))[:100]:
        try:
            yield LookupPackage.read(path)
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("跳过无效查询包 %s", path.name)


class Catalog:
    def __init__(self, ctx):
        self.ctx = ctx
        self.store = ctx.get("runs")
        self.installed = {}
        self.items = {}
        for item in packages():
            self.items.setdefault(item.name, item)

    def rows(self):
        return [
            dict(
                name=p.title,
                source="本地市场",
                catalog=p.name,
                revision=p.revision,
                state="ACTIVE" if p.name in self.installed else "未安装",
                reason=f"{p.name} {p.version} · 只读包内条目",
            )
            for p in self.items.values()
        ]

    def register(self, item):
        tool = item.build()
        if self.ctx.tools.get(tool.name):
            raise InvalidInput("已有同名工具")
        self.installed[item.name] = self.ctx.tools.register(tool)

    async def restore(self):
        async with self.store.lock:
            await self.store.db.execute(
                "CREATE TABLE IF NOT EXISTS lookup_installs(name TEXT PRIMARY KEY,revision TEXT)"
            )
            rows = await self.store.db.execute_fetchall("SELECT name,revision FROM lookup_installs")
        for name, revision in rows:
            item = self.items.get(name)
            if item and item.revision == revision:
                self.register(item)

    async def change(self, name, revision, install):
        item = self.items.get(name)
        if not item or item.revision != revision:
            raise InvalidInput("包已变化或不存在，请刷新")
        if install == (name in self.installed):
            return
        async with self.store.lock:
            try:
                if install:
                    self.register(item)
                    await self.store.db.execute(
                        "INSERT OR REPLACE INTO lookup_installs VALUES(?,?)", (name, revision)
                    )
                else:
                    await self.store.db.execute("DELETE FROM lookup_installs WHERE name=?", (name,))
                await self.store.db.commit()
            except BaseException:
                await self.store.db.rollback()
                if install and name in self.installed:
                    self.installed.pop(name)()
                raise
            if not install:
                self.installed.pop(name)()


async def apply(ctx):
    catalog = Catalog(ctx)
    await catalog.restore()
    ctx.provide("lookup_catalog", catalog)


plugin = dict(name="preset/catalog", apply=apply, inject=["tools", "runs"])
