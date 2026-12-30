"""可重建的分片目录。检查点与会话的原文库共同决定可见性。"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS prefix_heads(
 vault TEXT PRIMARY KEY REFERENCES vaults(vault) ON DELETE CASCADE,
 version TEXT NOT NULL, total INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS prefix_slots(
 vault TEXT, pos INTEGER, stop INTEGER NOT NULL, ref TEXT NOT NULL,
 PRIMARY KEY(vault,pos),FOREIGN KEY(vault) REFERENCES prefix_heads(vault) ON DELETE CASCADE,
 FOREIGN KEY(vault,ref) REFERENCES shards(vault,ref));
"""


class PrefixIndex:
    async def restore_prefix(self, thread, version, limit):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                """
                SELECT ref,pos,stop,total FROM vaults JOIN prefix_heads USING(vault)
                JOIN prefix_slots USING(vault)
                WHERE thread=? AND version=? ORDER BY pos LIMIT ?""",
                (thread, version, limit + 1),
            )
        if not rows or len(rows) != rows[0][3] or len(rows) > limit:
            return ()
        expected = 0
        groups = []
        for ref, start, end, _ in rows:
            if start != expected or not isinstance(end, int) or end <= start:
                return ()
            groups.append((ref, start, end))
            expected = end
        return tuple(groups)

    async def save_prefix(self, turn, groups, reused):
        async with self.lock:
            try:
                rows = await self.db.execute_fetchall(
                    """
                    SELECT vault,version,total FROM vaults LEFT JOIN prefix_heads USING(vault)
                    WHERE thread=?""",
                    (turn.thread_id,),
                )
                if not rows:
                    return
                vault, previous, count = rows[0]
                if not reused or (previous, count) != (turn.before, reused):
                    reused = 0
                    await self.db.execute("DELETE FROM prefix_heads WHERE vault=?", (vault,))
                await self.db.execute(
                    """INSERT INTO prefix_heads VALUES(?,?,?)
                    ON CONFLICT(vault) DO UPDATE SET version=excluded.version,total=excluded.total""",
                    (vault, turn.after, len(groups)),
                )
                await self.db.executemany(
                    "INSERT INTO prefix_slots VALUES(?,?,?,?)",
                    ((vault, start, end, ref) for ref, start, end in groups[reused:]),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
