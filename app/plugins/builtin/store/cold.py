"""冷层保留原始 UTF-8 字节，只有新写入的大段正文才尝试无损压缩。"""

import zlib
from contextlib import asynccontextmanager


def decode(value):
    return zlib.decompress(value).decode() if isinstance(value, bytes) else value


def encode(value):
    if len(value) < 4096:
        return value
    raw = value.encode()
    compressed = zlib.compress(raw, 1)
    return compressed if len(compressed) < len(raw) * 0.9 else value


class ColdStore:
    @asynccontextmanager
    async def journal_reader(self):
        async with self.reader() as db:
            if db is not self.db:
                await db.create_function("shard_text", 1, decode, deterministic=True)
            yield db

    async def setup_cold(self):
        await self.db.create_function("shard_text", 1, decode, deterministic=True)
        await self.db.executescript("""
            CREATE TABLE IF NOT EXISTS shard_links(
              vault TEXT,src TEXT,dst TEXT,PRIMARY KEY(vault,src,dst),
              FOREIGN KEY(vault,src) REFERENCES shards(vault,ref),
              FOREIGN KEY(vault,dst) REFERENCES shards(vault,ref));
            CREATE INDEX IF NOT EXISTS shard_order ON shards(vault);
            DROP TRIGGER IF EXISTS shard_search;
        """)

    async def link(self, thread, src, dst, remove=False):
        if src == dst:
            return False
        src, dst = sorted((src, dst))
        async with self.lock:
            if remove:
                cur = await self.db.execute(
                    """DELETE FROM shard_links WHERE src=? AND dst=?
                    AND vault=(SELECT vault FROM vaults WHERE thread=?)""",
                    (src, dst, thread),
                )
            else:
                cur = await self.db.execute(
                    """INSERT OR IGNORE INTO shard_links
                    SELECT v.vault,a.ref,b.ref FROM vaults v JOIN shards a ON a.vault=v.vault
                    JOIN shards b ON b.vault=v.vault WHERE v.thread=? AND a.ref=? AND b.ref=?""",
                    (thread, src, dst),
                )
            await self.db.commit()
            return cur.rowcount > 0

    async def related(self, thread, ref):
        async with self.journal_reader() as db:
            rows = await db.execute_fetchall(
                """SELECT CASE WHEN src=? THEN dst ELSE src END
                FROM shard_links JOIN vaults USING(vault) WHERE thread=? AND (src=? OR dst=?)
                ORDER BY 1 LIMIT 32""",
                (ref, thread, ref, ref),
            )
            return [row[0] for row in rows]

    async def candidates(self, thread):
        # 先定位最近的候选编号，再按需解压，避免对整个库展开原文。
        async with self.journal_reader() as db:
            return await db.execute_fetchall(
                """WITH recent AS MATERIALIZED (
                SELECT rowid FROM shards WHERE vault=(SELECT vault FROM vaults WHERE thread=?)
                ORDER BY rowid DESC LIMIT 256)
                SELECT ref,substr(shard_text(raw),1,2400),coalesce(summary,'')
                FROM shards s LEFT JOIN shard_refs USING(vault,ref)
                WHERE s.rowid IN (SELECT rowid FROM recent) ORDER BY s.rowid DESC""",
                (thread,),
            )
