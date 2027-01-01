"""能力包只包含显式选中的数据。导入逐项审阅，不安装也不运行。"""

import json
import re
from typing import Literal
from uuid import uuid4

from pydantic import Field

from app.agent.tools.common import redact_secrets
from app.common.exceptions import InvalidInput
from app.plugins.builtin.panels import Panel
from app.plugins.sdk import unique
from app.plugins.tool_spec import Spec, ToolSpec


class Entry(Spec):
    kind: Literal["tool", "app", "skill", "recipe"]
    spec: dict


class Bundle(Spec):
    api: Literal["capability:v1"]
    items: list[Entry] = Field(min_length=1, max_length=20)


def check(value):
    if isinstance(value, str):
        if redact_secrets(value) != value or re.search(
            r"(?i)(sk-[\w-]{16,}|gh[pousr]_[\w]{16,}|github_pat_|-----BEGIN .*PRIVATE KEY|bearer\s+[\w.-]+|(?:password|secret|api[_-]?key|token)\s*[:=])",
            value,
        ):
            raise InvalidInput("检测到可能的凭据，已拒绝该内容")
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in {"token", "password", "secret", "api_key", "authorization"}:
                raise InvalidInput("不支持凭据字段")
            check(key)
            check(item)
    elif isinstance(value, list):
        for item in value:
            check(item)


def validate(c, data):
    if not isinstance(data, str) or len(data.encode()) > 256000:
        raise InvalidInput("能力包文件过大")
    try:
        obj = json.loads(data, object_pairs_hook=unique)
        if isinstance(obj, dict) and obj.get("api") == "sheet:v1" and set(obj) == {"api", "spec"}:
            obj = dict(api="capability:v1", items=[dict(kind="app", spec=obj["spec"])])
        pack = Bundle.model_validate(obj)
    except (ValueError, RecursionError) as exc:
        raise InvalidInput("请检查能力包格式或版本") from exc
    keys = set()
    for entry in pack.items:
        kind = entry.kind
        if kind in ("tool", "app"):
            entry.spec = (
                (ToolSpec if kind == "tool" else Panel).model_validate(entry.spec).model_dump()
            )
        else:
            service = c.services({"skill": "experience", "recipe": "workflows"}[kind])
            if not hasattr(service, "portable"):
                raise InvalidInput("需要先启用对应的技能或工作流插件")
            entry.spec = service.portable(entry.spec)
        check(entry.spec)
        key = (kind, entry.spec.get("name") or json.dumps(entry.spec))
        if key in keys or len(json.dumps(entry.spec, ensure_ascii=False)) > 24000:
            raise InvalidInput("重复能力或内容过长")
        keys.add(key)
    if len(pack.model_dump_json().encode()) > 256000:
        raise InvalidInput("展开后内容过长")
    return pack


class Packs:
    async def setup(self, c):
        await c.db.execute(
            "CREATE TABLE IF NOT EXISTS saved_templates(id TEXT PRIMARY KEY,root TEXT,body TEXT)"
        )

    async def items(self, c, root, thread):
        await self.setup(c)
        result = []
        for item in await c.services("studio").list(root, thread):
            if item["active"]:
                result.append(dict(kind=item["kind"], spec=item["spec"]))
        if xp := c.services("experience"):
            result.extend(
                dict(kind="skill", spec=dict(steps=x["steps"]))
                for x in await xp.items(c, root, "")
                if x["active"]
            )
        if engine := c.services("workflows"):
            result.extend(dict(kind="recipe", spec=r["spec"]) for r in await engine.list(c, root))
        rows = await c.rows(
            "SELECT * FROM saved_templates WHERE root=? ORDER BY rowid DESC LIMIT 50", root
        )
        result.extend(dict(kind="recipe", spec=json.loads(x["body"]), local=x["id"]) for x in rows)
        return result

    async def change(self, c, root, thread, verb, body):
        await self.setup(c)
        if verb == "remove":
            await c.db.execute(
                "DELETE FROM saved_templates WHERE root=? AND id=?", (root, body["id"])
            )
            return
        pack = validate(c, body["data"])
        if verb == "preview":
            return pack.model_dump()
        if verb != "import" or len(pack.items) != 1:
            raise InvalidInput("请逐项确认导入")
        entry = pack.items[0]
        if entry.kind == "skill":
            return await c.services("experience").receive(c, root, entry.spec)
        if entry.kind == "recipe":
            await c.db.execute(
                "INSERT INTO saved_templates VALUES(?,?,?)",
                (uuid4().hex, root, json.dumps(entry.spec)),
            )
            return
        studio = c.services("studio")
        return await studio.draft(
            root, "", entry.kind, studio.types[entry.kind].model_validate(entry.spec)
        )


def apply(ctx):
    ctx.provide("packs", Packs())


plugin = dict(name="preset/packs", apply=apply)
