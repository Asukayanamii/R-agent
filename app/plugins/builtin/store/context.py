"""原始消息只追加，引用和可重建的历史投影单独存储。"""

import asyncio
import hashlib
import json
from uuid import uuid4

import aiosqlite

from app.agent.messages import build_history
from app.harness.events import HistoryResponse

from .cold import ColdStore, encode
from .shards import capture

SCHEMA = """
CREATE TABLE IF NOT EXISTS vaults(thread TEXT PRIMARY KEY, vault TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS shards(
    vault TEXT, ref TEXT, kind TEXT, raw TEXT NOT NULL, PRIMARY KEY(vault,ref)
);
CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON shards
BEGIN SELECT RAISE(ABORT,'immutable shard'); END;
CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON shards
BEGIN SELECT RAISE(ABORT,'immutable shard'); END;
CREATE TRIGGER IF NOT EXISTS immutable_insert BEFORE INSERT ON shards
WHEN EXISTS(SELECT 1 FROM shards WHERE vault=new.vault AND ref=new.ref)
BEGIN SELECT RAISE(IGNORE); END;
CREATE TABLE IF NOT EXISTS shard_refs(
    vault TEXT,ref TEXT,mode TEXT,summary TEXT,
    PRIMARY KEY(vault,ref), FOREIGN KEY(vault,ref) REFERENCES shards(vault,ref)
);
CREATE TABLE IF NOT EXISTS tool_refs(
    vault TEXT,call TEXT,ref TEXT,pos INTEGER, PRIMARY KEY(vault,call)
);
CREATE TABLE IF NOT EXISTS history_heads(thread TEXT PRIMARY KEY, version TEXT, size INTEGER, meta TEXT);
CREATE TABLE IF NOT EXISTS history_sources(
    thread TEXT PRIMARY KEY REFERENCES history_heads(thread) ON DELETE CASCADE,
    raw_size INTEGER NOT NULL, compaction TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history_rows(
    thread TEXT,pos INTEGER,full TEXT,brief TEXT, PRIMARY KEY(thread,pos)
);
"""


def brief_row(m):
    if not m.tool_calls and len(m.content) <= 4000:
        return m
    return m.model_copy(
        update={
            "content": m.content[:4000],
            "truncated": len(m.content) > 4000,
            "tool_calls": [
                t.model_copy(update=dict(args={}, result=None, error=None, diff=None))
                for t in m.tool_calls
            ],
        }
    )


def _digest(m):
    # 普通文本无需先构建完整 JSON。工具参数、回执和差异都影响投影。
    if m.tool_calls:
        return hashlib.sha256(m.model_dump_json().encode()).digest()
    h = hashlib.sha256(json.dumps([m.role, m.id, m.truncated]).encode())
    h.update(m.content.encode())
    return h.digest()


def _changes(messages, existing):
    changed = []
    for i, m in enumerate(messages):
        digest = _digest(m)
        if existing.get(i) != digest:
            changed.append((i, digest))
    return changed


def _serialize(thread, messages, changes, offset=0):
    # executemany 在数据库工作线程逐行消费，不在事件循环堆积整份 JSON。
    for i, digest in changes:
        m = messages[i]
        brief = brief_row(m)
        yield (
            thread,
            i + offset,
            m.model_dump_json(),
            None if brief is m else brief.model_dump_json(),
            digest,
        )


class Journal(ColdStore):
    capture = staticmethod(capture)

    async def setup_journal(self):
        await self.db.executescript(SCHEMA)
        columns = await self.db.execute_fetchall("PRAGMA table_info(history_rows)")
        if "digest" not in {row[1] for row in columns}:
            await self.db.execute("ALTER TABLE history_rows ADD COLUMN digest BLOB")
        self.projection_lock = asyncio.Lock()
        await self.setup_cold()
        try:
            await self.db.executescript("""
              CREATE VIRTUAL TABLE IF NOT EXISTS shard_fts USING fts5(
                  raw, content='shards',content_rowid='rowid', tokenize='trigram');
              CREATE TEMP TRIGGER IF NOT EXISTS shard_text_index AFTER INSERT ON shards
              BEGIN INSERT INTO shard_fts(rowid,raw) VALUES(new.rowid,shard_text(new.raw)); END;
            """)
            self.fts = True
        except aiosqlite.OperationalError:
            self.fts = False

    async def forget_thread(self, thread):
        # 断开映射。复用 thread_id 也不能重新打开原会话。
        for table in ("vaults", "history_heads", "history_rows"):
            await self.db.execute(f"DELETE FROM {table} WHERE thread=?", (thread,))

    async def append_shards(self, thread, rows):
        if len(rows) > 1:
            async with self.reader() as db:
                known = {
                    row[0]
                    for row in await db.execute_fetchall(
                        "SELECT ref FROM shards JOIN vaults USING(vault) WHERE thread=?", (thread,)
                    )
                }
            rows = [row for row in rows if row[0] not in known]
        if not rows:
            return
        rows = await asyncio.to_thread(
            lambda: [(ref, kind, encode(raw), calls) for ref, kind, raw, calls in rows]
        )
        async with self.lock:
            try:
                await self.db.execute(
                    "INSERT OR IGNORE INTO vaults VALUES(?,?)", (thread, uuid4().hex)
                )
                vault = (
                    await self.db.execute_fetchall(
                        "SELECT vault FROM vaults WHERE thread=?", (thread,)
                    )
                )[0][0]
                await self.db.executemany(
                    "INSERT INTO shards VALUES(?,?,?,?)",
                    [(vault, ref, kind, raw) for ref, kind, raw, _ in rows],
                )
                await self.db.executemany(
                    "INSERT OR IGNORE INTO tool_refs VALUES(?,?,?,?)",
                    [(vault, call, ref, pos) for ref, _, _, calls in rows for call, pos in calls],
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise

    async def set_reference(self, thread, ref, mode, summary):
        async with self.lock:
            cur = await self.db.execute(
                """INSERT OR REPLACE INTO shard_refs
                SELECT vault,ref,?,? FROM shards JOIN vaults USING(vault) WHERE thread=? AND ref=?""",
                (mode, summary, thread, ref),
            )
            await self.db.commit()
            return bool(cur.rowcount)

    async def references(self, thread):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                """SELECT ref,mode,summary FROM shard_refs
                JOIN vaults USING(vault) WHERE thread=? AND mode!='auto'""",
                (thread,),
            )
        return {ref: (mode, summary) for ref, mode, summary in rows}

    async def list_shards(self, thread, query="", offset=0):
        params = [thread]
        match = ""
        if query and self.fts and len(query) >= 3 and "\x00" not in query:
            match = " AND s.rowid IN (SELECT rowid FROM shard_fts WHERE shard_fts MATCH ?)"
            params.append('"' + query.replace('"', '""') + '"')
        elif query:
            match = " AND instr(lower(shard_text(raw)),lower(?))>0"
            params.append(query)
        async with self.journal_reader() as db:
            rows = await db.execute_fetchall(
                """SELECT ref,kind,coalesce(mode,'auto'),length(shard_text(raw)),
                substr(shard_text(raw),1,160),substr(summary,1,120) FROM shards s JOIN vaults USING(vault)
                LEFT JOIN shard_refs USING(vault,ref) WHERE thread=?"""
                + match
                + " ORDER BY s.rowid DESC LIMIT 16 OFFSET ?",
                (*params, offset),
            )
        return [
            dict(ref=r, kind=k, mode=m, chars=n, preview=p, summary=s) for r, k, m, n, p, s in rows
        ]

    async def read_shard(self, thread, ref, offset=0):
        async with self.journal_reader() as db:
            rows = await db.execute_fetchall(
                """SELECT substr(shard_text(raw),?,6001) FROM shards JOIN vaults USING(vault)
                WHERE thread=? AND ref=?""",
                (offset + 1, thread, ref),
            )
        if not rows:
            return "引用不存在"
        raw = rows[0][0]
        return raw[:6000] + (f"\n下一页 offset={offset + 6000}" if len(raw) > 6000 else "")

    async def recall_tool(self, thread, call):
        async with self.journal_reader() as db:
            rows = await db.execute_fetchall(
                """SELECT json_extract(shard_text(raw),'$['||pos||'].content')
                FROM tool_refs JOIN vaults USING(vault) JOIN shards USING(vault,ref)
                WHERE thread=? AND call=?""",
                (thread, call),
            )
        return rows[0][0] if rows and isinstance(rows[0][0], str) else None

    async def cache_history(self, thread, version, view):
        async with self.projection_lock:
            return await self._write_history(thread, version, view)

    async def warm_history(self, turn):
        """只为连续的纯文本追加复用投影。工具配对可能改变旧卡片，需走完整路径。"""
        values = turn.final.values
        messages = values.get("messages", [])
        compaction = json.dumps(values.get("compaction") or {}, sort_keys=True, default=str)
        source = (len(messages), compaction)
        async with self.projection_lock:
            if turn.before and turn.appended and len(turn.appended) < len(messages):
                start = len(messages) - len(turn.appended)
                tail = messages[start:]
                if all(
                    m.id
                    and turn.appended.get(i) == m.id
                    and m.type in ("human", "ai")
                    and not getattr(m, "tool_calls", None)
                    for i, m in enumerate(tail, start)
                ):
                    async with self.lock:
                        heads = await self.db.execute_fetchall(
                            """SELECT size,meta FROM history_heads JOIN history_sources USING(thread)
                            WHERE thread=? AND version=? AND raw_size=? AND compaction=?""",
                            (turn.thread_id, turn.before, len(messages) - len(tail), compaction),
                        )
                    if heads:
                        offset, meta = heads[0]
                        view = await asyncio.to_thread(build_history, {"messages": tail})
                        changes = await asyncio.to_thread(_changes, view.messages, {})
                        return await self._commit_projection(
                            turn.thread_id, turn.after, view, changes, meta, source, offset
                        )
            view = await asyncio.to_thread(build_history, values)
            # 没有正文的未配对调用可能挂到后续消息。
            if not view.messages or not view.messages[-1].content:
                source = None
            return await self._write_history(turn.thread_id, turn.after, view, source)

    async def _write_history(self, thread, version, view, source=None):
        async with self.reader() as db:
            existing = dict(
                await db.execute_fetchall(
                    "SELECT pos,digest FROM history_rows WHERE thread=?", (thread,)
                )
            )
        changes = await asyncio.to_thread(_changes, view.messages, existing)
        meta = view.compaction.model_dump_json() if view.compaction else None
        return await self._commit_projection(thread, version, view, changes, meta, source)

    async def _commit_projection(self, thread, version, view, changes, meta, source, offset=0):
        size = offset + len(view.messages)
        async with self.lock:
            if await self.latest_checkpoint(thread) != version:
                return
            try:
                await self.db.execute(
                    "DELETE FROM history_rows WHERE thread=? AND pos>=?", (thread, size)
                )
                await self.db.executemany(
                    "INSERT OR REPLACE INTO history_rows(thread,pos,full,brief,digest) VALUES(?,?,?,?,?)",
                    _serialize(thread, view.messages, changes, offset),
                )
                await self.db.execute(
                    "INSERT OR REPLACE INTO history_heads VALUES(?,?,?,?)",
                    (thread, version, size, meta),
                )
                if source:
                    await self.db.execute(
                        "INSERT OR REPLACE INTO history_sources VALUES(?,?,?)", (thread, *source)
                    )
                await self.db.commit()
                return len(changes)
            except BaseException:
                await self.db.rollback()
                raise

    async def history_page(self, thread, version, limit, before, brief):
        async with self.lock:
            data = await self.db.execute_fetchall(
                "SELECT size,meta FROM history_heads WHERE thread=? AND version=?",
                (thread, version),
            )
            if not data:
                return None
            size, meta = data[0]
            end = min(size, before) if before is not None else size
            start = max(0, end - limit)
            col = "coalesce(brief,full)" if brief else "full"
            rows = await self.db.execute_fetchall(
                f"SELECT {col} FROM history_rows WHERE thread=? AND pos>=? AND pos<? ORDER BY pos",
                (thread, start, end),
            )
        try:
            if len(rows) != end - start:
                raise ValueError("incomplete page")
            return HistoryResponse(
                thread_id=thread,
                start=start,
                next_before=start or None,
                messages=[json.loads(row[0]) for row in rows],
                compaction=json.loads(meta) if meta else None,
            )
        except (ValueError, TypeError):
            async with self.projection_lock, self.lock:
                cursor = await self.db.execute(
                    "DELETE FROM history_heads WHERE thread=? AND version=?", (thread, version)
                )
                if cursor.rowcount:
                    await self.db.execute("DELETE FROM history_rows WHERE thread=?", (thread,))
                await self.db.commit()
            return None
