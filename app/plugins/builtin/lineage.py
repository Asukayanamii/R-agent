"""分支只记录来源，分叉后的会话、任务与运行记录分别保存。"""


class Lineage:
    def __init__(self, center):
        self.center = center

    async def link(self, source, child, run, isolated):
        await self.center.db.execute(
            "INSERT INTO branches VALUES(?,?,?,?)", (source, child, run, int(isolated))
        )

    async def relatives(self, thread):
        return await self.center.rows(
            """SELECT * FROM branches WHERE source=? OR child=?
            ORDER BY (child=?) DESC,rowid DESC LIMIT 100""",
            thread,
            thread,
            thread,
        )

    async def forget(self, thread):
        await self.center.db.execute(
            "DELETE FROM branches WHERE child=? OR source=?", (thread, thread)
        )


async def apply(ctx):
    center = ctx.get("task_center")
    await center.db.executescript("""
        CREATE TABLE IF NOT EXISTS branches(source TEXT,child TEXT PRIMARY KEY,run TEXT,isolated INTEGER);
        CREATE INDEX IF NOT EXISTS branches_source ON branches(source);
    """)
    ctx.provide("lineage", Lineage(center))


plugin = dict(name="builtin/lineage", apply=apply, inject=["task_center"])
