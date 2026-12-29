"""对文件做内容分块去重。外键和删除触发器共同管理引用生命周期。"""

import asyncio
import hashlib
import json
import os
import re
import tempfile
import zipfile
import zlib
from contextlib import asynccontextmanager

import aiosqlite

from app.common.exceptions import InvalidInput

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_blocks(
    digest TEXT PRIMARY KEY, content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshot_refs(
    run_id TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(run_id,path,digest),
    FOREIGN KEY(run_id,path) REFERENCES run_files(run_id,path) ON DELETE CASCADE,
    FOREIGN KEY(digest) REFERENCES snapshot_blocks(digest)
);
CREATE INDEX IF NOT EXISTS snapshot_lookup ON snapshot_refs(digest);
CREATE TRIGGER IF NOT EXISTS snapshot_gc AFTER DELETE ON snapshot_refs BEGIN
    DELETE FROM snapshot_blocks WHERE digest=OLD.digest AND NOT EXISTS
        (SELECT 1 FROM snapshot_refs WHERE digest=OLD.digest);
END;
"""
BLOCK = 65536


def blocks(data):
    """按内容选锚点。下限 8 KiB，上限 64 KiB，哈希只用于确定分界。"""
    pos = 0
    while pos < len(data):
        end = min(len(data), pos + BLOCK)
        for m in ANCHORS.finditer(data, pos + 8192, end):
            cut = m.end()
            if zlib.crc32(data[cut - 64 : cut]) & 511 == 0:
                end = cut
                break
        yield data[pos:end]
        pos = end


ANCHORS = re.compile(rb"[\n\x00\x7f\xff]")


def pack(turn):
    blobs, files, refs = {}, [], []
    for path, (before, after) in turn.changes.items():
        if before == after:
            continue

        def manifest(data):
            if data is None:
                return None
            names = []
            for part in blocks(data):
                name = hashlib.sha256(part).hexdigest()
                if name not in blobs:
                    blobs[name] = zlib.compress(part, 3)
                names.append(name)
                refs.append((turn.id, path, name))
            return json.dumps(names).encode()

        files.append(
            (turn.id, path, manifest(before), manifest(after), len(before or b"") + len(after))
        )
    return list(blobs.items()), files, set(refs)


def unpack(files, blocks):
    decoded = {}

    def restore(raw):
        if raw is None:
            return None
        parts = []
        for key in json.loads(raw):
            if key not in decoded:
                content = zlib.decompress(blocks[key])
                if hashlib.sha256(content).hexdigest() != key:
                    raise InvalidInput("文件快照校验失败，未修改工作区")
                decoded[key] = content
            parts.append(decoded[key])
        return b"".join(parts)

    try:
        return [
            (p, restore(a), restore(b), d) if coded else (p, a, b, d) for p, a, b, d, coded in files
        ]
    except (KeyError, ValueError, zlib.error) as error:
        raise InvalidInput("文件快照不完整，未修改工作区") from error


def budget():
    try:
        return max(0, int(os.getenv("AGENT_SNAPSHOT_MB", "0"))) * 1024 * 1024
    except ValueError:
        return 0


class Snapshots:
    async def setup_snapshots(self):
        columns = await self.db.execute_fetchall("PRAGMA table_info(run_files)")
        if "raw_bytes" not in {c[1] for c in columns}:
            await self.db.execute("ALTER TABLE run_files ADD COLUMN raw_bytes INTEGER")
        await self.db.executescript(SCHEMA)

    async def save_files(self, packed):
        blocks, files, refs = packed
        await self.db.executemany("INSERT OR IGNORE INTO snapshot_blocks VALUES(?,?)", blocks)
        await self.db.executemany(
            "INSERT INTO run_files(run_id,path,original,updated,raw_bytes) VALUES(?,?,?,?,?)", files
        )
        await self.db.executemany("INSERT INTO snapshot_refs VALUES(?,?,?)", list(refs))

    @asynccontextmanager
    async def reader(self):
        if not self.path or str(self.path) == ":memory:":
            async with self.lock:
                yield self.db
            return
        async with aiosqlite.connect(self.path, timeout=10) as db:
            await db.execute("PRAGMA query_only=ON")
            await db.execute("BEGIN")
            yield db

    async def files(self, thread_id, key, db=None):
        db = db or self.db
        rows = await db.execute_fetchall(
            "SELECT f.path,f.original,f.updated,f.decision,f.raw_bytes IS NOT NULL "
            "FROM run_files f JOIN runs r ON r.id=f.run_id WHERE r.thread_id=? AND f.run_id=?",
            (thread_id, key),
        )
        if not rows:
            return []
        parts = await db.execute_fetchall(
            "SELECT digest,content FROM snapshot_blocks WHERE digest IN "
            "(SELECT digest FROM snapshot_refs WHERE run_id=?)",
            (key,),
        )
        return await asyncio.to_thread(unpack, rows, dict(parts))

    async def _usage(self, thread_id):
        count, original, manifest, decided = (
            await self.db.execute_fetchall(
                """SELECT count(*),coalesce(sum(coalesce(raw_bytes,coalesce(length(original),0)+length(updated))),0),
            coalesce(sum(coalesce(length(original),0)+length(updated)),0),coalesce(sum(decision!=''),0)
            FROM run_files f JOIN runs r ON r.id=f.run_id WHERE r.thread_id=?""",
                (thread_id,),
            )
        )[0]
        blocks = (
            await self.db.execute_fetchall(
                """SELECT coalesce(sum(length(content)),0) FROM snapshot_blocks WHERE digest IN
            (SELECT digest FROM snapshot_refs f JOIN runs r ON r.id=f.run_id WHERE r.thread_id=?)""",
                (thread_id,),
            )
        )[0][0]
        return dict(
            files=count, raw=original, stored=blocks + manifest, decided=decided, limit=budget()
        )

    async def trim(self, thread_id):
        cap = budget()
        if cap:
            while (await self._usage(thread_id))["stored"] > cap:
                cur = await self.db.execute(
                    """
                    DELETE FROM run_files WHERE rowid IN (
                    SELECT f.rowid FROM runs r JOIN run_files f ON f.run_id=r.id
                    WHERE thread_id=? AND f.decision!='' AND coalesce(json_extract(r.report,'$.pinned'),0)=0
                    ORDER BY r.rowid LIMIT 1)""",
                    (thread_id,),
                )
                if not cur.rowcount:
                    break

    async def storage(self, thread_id, clear=False):
        async with self.lock:
            if clear:
                await self.db.execute(
                    "DELETE FROM run_files WHERE decision!='' AND run_id IN "
                    "(SELECT id FROM runs WHERE thread_id=? AND coalesce(json_extract(report,'$.pinned'),0)=0)",
                    (thread_id,),
                )
                await self.db.commit()
            return await self._usage(thread_id)

    async def archive(self, thread_id):
        """按轮流式构建 ZIP，文件名只用数字和固定字串。"""
        handle = tempfile.SpooledTemporaryFile(max_size=2**20)
        try:
            async with self.reader() as db:
                runs = await db.execute_fetchall(
                    "SELECT id FROM runs WHERE thread_id=? ORDER BY rowid", (thread_id,)
                )
                with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    index = []
                    for (key,) in runs:
                        for path, old, new, decision in await self.files(thread_id, key, db):
                            prefix = str(len(index) + 1)
                            index.append(
                                dict(
                                    run_id=key,
                                    path=path,
                                    decision=decision,
                                    folder=prefix,
                                    created=old is None,
                                )
                            )
                            if old is not None:
                                await asyncio.to_thread(archive.writestr, prefix + "/before", old)
                            await asyncio.to_thread(archive.writestr, prefix + "/after", new)
                    archive.writestr(
                        "manifest.json", json.dumps(index, ensure_ascii=False, indent=2)
                    )
            handle.seek(0)
            return handle
        except BaseException:
            handle.close()
            raise
