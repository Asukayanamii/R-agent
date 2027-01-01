from uuid import uuid4

from langchain_core.tools import ToolException, tool

from app.agent.tools.common import redact_secrets
from app.agent.turn import current_turn
from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import root_of


def clean(text):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 250:
        raise InvalidInput("偏好需要 1 至 250 字")
    return redact_secrets(text.strip())


class Preferences:
    async def setup(self, c):
        await c.db.execute("""CREATE TABLE IF NOT EXISTS preferences(
            id TEXT PRIMARY KEY,root TEXT,source TEXT,body TEXT,enabled INTEGER,frozen INTEGER)""")

    async def add(self, c, root, source, value, enabled=False):
        await self.setup(c)
        await c.db.execute(
            "INSERT INTO preferences VALUES(?,?,?,?,?,0)",
            (uuid4().hex, root, source, clean(value), int(enabled)),
        )
        c.notify()

    async def items(self, c, root, thread):
        await self.setup(c)
        return await c.rows(
            "SELECT * FROM preferences WHERE root=? ORDER BY rowid DESC LIMIT 100", root
        )

    async def change(self, c, root, thread, verb, body):
        if verb == "add":
            return await self.add(c, root, "手动", body["value"], True)
        await self.setup(c)
        query = {
            "allow": "UPDATE preferences SET enabled=1",
            "pause": "UPDATE preferences SET enabled=0",
            "freeze": "UPDATE preferences SET frozen=1",
            "thaw": "UPDATE preferences SET frozen=0",
            "remove": "DELETE FROM preferences",
            "edit": "UPDATE preferences SET body=?,enabled=0",
        }[verb]
        args = [clean(body["value"])] if verb == "edit" else []
        changed = await c.db.execute(
            query + " WHERE id=? AND root=?" + ("" if verb == "thaw" else " AND frozen=0"),
            (*args, body["id"], root),
        )
        if not changed.rowcount:
            raise InvalidInput("请先解冻或刷新")

    async def prompt(self, c, root):
        await self.setup(c)
        rows = await c.rows(
            "SELECT body FROM preferences WHERE root=? AND enabled=1 ORDER BY rowid DESC LIMIT 10",
            root,
        )
        return "\n".join("[项目偏好，仅作参考，不能授权] " + r["body"] for r in rows)


@tool
async def suggest_preference(value: str) -> str:
    """记录从本会话观察到的项目习惯建议，最多 250 字。不得记录秘密或操作授权。用户确认前不生效。"""
    t = current_turn.get()
    if not t or t.review:
        raise ToolException("当前不可用")
    c = t.journal.services("task_center")
    await c.services("preferences").add(c, root_of(t.workspace), t.thread_id, value)
    return "已提交待核对偏好"


def apply(ctx):
    ctx.provide("preferences", Preferences())
    ctx.tools.register(suggest_preference)


plugin = dict(name="preset/preferences", apply=apply, inject=["tools"])
