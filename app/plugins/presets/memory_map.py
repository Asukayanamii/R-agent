from app.common.exceptions import InvalidInput


class MemoryMap:
    async def items(self, c, root, thread):
        notes = (await c.overview(root, "notes"))["notes"]
        nodes = [
            dict(
                id=n["id"],
                label=n["body"],
                topic=n["category"],
                source=n["source"],
                stale=n["stale"],
                active=bool(n["enabled"]),
            )
            for n in notes[:60]
        ]
        shared = c.services("shared_memory")
        if shared and thread:
            try:
                if await shared.root(thread) == root:
                    for entry in await shared.search(thread, "", "", 0):
                        nodes.append(
                            dict(
                                id="ref:" + entry["ref"],
                                topic=entry["topic"],
                                label=entry["excerpt"],
                                source=entry["ref"],
                                shared=True,
                                conflict=entry["possible_conflict"],
                            )
                        )
            except InvalidInput:
                pass
        return [dict(nodes=nodes, total=len(notes))] if nodes else []

    async def change(self, c, root, thread, verb, body):
        if (
            verb != "correct"
            or not isinstance(body["value"], str)
            or not 1 <= len(body["value"].strip()) <= 1200
        ):
            raise InvalidInput("请填写有效的更正内容")
        result = await c.db.execute(
            """UPDATE project_notes SET body=?,enabled=0 WHERE root=? AND id=? AND body=?""",
            (body["value"].strip(), root, body["id"], body["original"]),
        )
        if not result.rowcount:
            raise InvalidInput("项目记忆已变更，请刷新")


def apply(ctx):
    ctx.provide("memory_map", MemoryMap())


plugin = dict(name="preset/memory_map", apply=apply)
