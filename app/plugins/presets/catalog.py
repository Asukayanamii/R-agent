"""随包和本地只读目录。已批准版本按内容指纹固定。"""

import asyncio
import hashlib
import logging
import os
import sys
from pathlib import Path

from app.common.exceptions import InvalidInput
from app.plugins import catalog_remote
from app.plugins.builtin.plugin_policy import policy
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
        self.approved = {}
        self.items = {}
        self.remote = {}
        for item in packages():
            self.items.setdefault(item.name, item)

    async def fetch(self):
        url = os.getenv("R_AGENT_CATALOG_URL")
        digest = os.getenv("R_AGENT_CATALOG_SHA256", "").lower()
        if not url or getattr(sys, "frozen", False):
            return
        try:
            async with asyncio.timeout(10):
                host, items = await asyncio.to_thread(catalog_remote.download, url, digest)
            for item in items:
                if item.name not in self.items:
                    self.items[item.name] = item
                    self.remote[item.name] = host
        except Exception as exc:
            logging.getLogger(__name__).warning("远程目录不可用 (%s)", type(exc).__name__)

    def revision(self, item):
        if item.name not in self.remote:
            return item.revision
        source = self.remote[item.name] + "|" + item.revision
        return hashlib.sha256(source.encode()).hexdigest()

    def metadata(self, p):
        revision = self.revision(p)
        prior = self.approved.get(p.name)
        changed = bool(prior and prior != revision)
        return dict(
            version=p.version,
            permission=p.permission,
            previous_revision=prior,
            changed=changed,
            state="ACTIVE" if p.name in self.installed else "待复核" if changed else "未安装",
            reason=f"{p.name} {p.version} · {p.permission} · 只读包内条目"
            + (f" · 已批准摘要 {prior[:12]} 与当前版本不符" if changed else ""),
        )

    def rows(self):
        return [
            dict(
                name=p.title,
                source=self.remote.get(p.name, "本地市场"),
                catalog=p.name,
                revision=self.revision(p),
                **self.metadata(p),
            )
            for p in self.items.values()
        ]

    def register(self, item):
        tool = (
            catalog_remote.build(item, policy(self.ctx).quotas)
            if item.name in self.remote
            else item.build()
        )
        if self.ctx.tools.get(tool.name):
            raise InvalidInput("已有同名工具")
        self.installed[item.name] = self.ctx.tools.register(tool)

    async def restore(self):
        async with self.store.lock:
            await self.store.db.execute(
                "CREATE TABLE IF NOT EXISTS lookup_installs(name TEXT PRIMARY KEY,revision TEXT)"
            )
            rows = await self.store.db.execute_fetchall("SELECT name,revision FROM lookup_installs")
        self.approved = dict(rows)
        for name, revision in rows:
            item = self.items.get(name)
            if item and self.revision(item) == revision:
                self.register(item)

    async def change(self, name, revision, install):
        item = self.items.get(name)
        if not item or self.revision(item) != revision:
            raise InvalidInput("包已变化或不存在，请刷新")
        if (install and name in self.installed) or (not install and name not in self.approved):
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
            if install:
                self.approved[name] = revision
            else:
                self.approved.pop(name, None)
                if name in self.installed:
                    self.installed.pop(name)()


async def apply(ctx):
    catalog = Catalog(ctx)
    await catalog.fetch()
    await catalog.restore()
    ctx.provide("lookup_catalog", catalog)


plugin = dict(name="preset/catalog", apply=apply, inject=["tools", "runs"])
