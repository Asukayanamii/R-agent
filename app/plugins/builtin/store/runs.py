"""回合台账。保留最近 100 次及其内置文件工具快照，检查点由 LangGraph 独立管理。"""

import asyncio
import json
import logging

import aiosqlite

from app.agent.tools.common import redact_secrets
from app.agent.tools.diff import build_diff
from app.common.exceptions import InvalidInput

from .context import Journal
from .snapshots import Snapshots, pack

SCHEMA = """
CREATE TABLE IF NOT EXISTS resume_budget (
    thread_id TEXT PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS advice_windows(thread_id TEXT PRIMARY KEY, start_row INTEGER);
CREATE TABLE IF NOT EXISTS skill_tests(
    thread TEXT, advice TEXT, report TEXT, checked TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS skill_tests_thread ON skill_tests(thread);
CREATE TABLE IF NOT EXISTS prior_guidance(thread_id TEXT PRIMARY KEY, advice TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_guidance (
    thread_id TEXT PRIMARY KEY, advice TEXT NOT NULL, enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, report TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_by_thread ON runs(thread_id);
CREATE TABLE IF NOT EXISTS run_files (
    run_id TEXT NOT NULL, path TEXT NOT NULL, original BLOB, updated BLOB NOT NULL,
    decision TEXT NOT NULL DEFAULT '', PRIMARY KEY(run_id, path),
    FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE
);
"""


class Runs(Snapshots, Journal):
    def __init__(self, path):
        self.path = path
        self.lock = asyncio.Lock()

    async def open(self):
        self.db = await aiosqlite.connect(self.path or ":memory:")
        await self.db.execute("PRAGMA busy_timeout=10000")
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.execute("PRAGMA foreign_keys=ON")
        await self.db.executescript(SCHEMA)
        await self.setup_snapshots()
        await self.setup_journal()

    async def latest_checkpoint(self, thread_id):
        if not self.path or self.path == ":memory:":
            return None
        rows = await self.db.execute_fetchall(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id=? AND checkpoint_ns='' "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (thread_id,),
        )
        return rows[0][0] if rows else None

    async def performance(self, thread_id, *, turn=None):
        rows = await self.db.execute_fetchall(
            "SELECT report FROM runs WHERE thread_id=? ORDER BY rowid DESC LIMIT 20", (thread_id,)
        )
        result = {}
        records = [json.loads(row[0]) for row in rows]
        if turn and turn.router:
            turn.route_outcomes = turn.router.outcomes(records)
        for record in records:
            for s in record.get("spans", []):
                if s["kind"] == "model":
                    result.setdefault(s["name"], []).append(
                        (
                            s.get("ok"),
                            s.get("ttft_ms", s.get("duration_ms", 0)),
                            s.get("cached_tokens", 0) / max(1, s.get("input_tokens", 0)),
                        )
                    )
        return result

    async def continuation(self, thread_id):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT payload FROM resume_budget WHERE thread_id=?", (thread_id,)
            )
            return json.loads(rows[0][0]) if rows else {}

    async def _evaluate(self, turn, report):
        trials = self.services("policy_trials") if hasattr(self, "services") else None
        if not hasattr(trials, "compare"):
            return
        rows = await self.db.execute_fetchall(
            """
          SELECT r.rowid>w.start_row,json_extract(report,'$.task_id'),json_extract(report,'$.status'),
            json_extract(report,'$.guidance'),json_extract(report,'$.task_tokens'),
            json_extract(report,'$.route'),json_extract(report,'$.workspace')
          FROM runs r JOIN advice_windows w USING(thread_id)
          WHERE r.thread_id=? ORDER BY r.rowid DESC LIMIT 60""",
            (turn.thread_id,),
        )
        metrics = trials.compare(report, rows)
        if metrics:
            report["comparison"] = metrics
            if metrics["rollback"]:
                cursor = await self.db.execute(
                    "UPDATE run_guidance SET enabled=0 WHERE thread_id=? AND enabled=1 AND advice=?",
                    (turn.thread_id, turn.guidance),
                )
                report["guidance_disabled"] = cursor.rowcount > 0

    async def save(self, turn):
        archive = None
        if turn.journal and turn.final:
            started = turn.ms()
            await self.capture(turn, turn.final.values.get("messages", []))
            archive = (started, turn.ms())
        report = turn.report()
        policy = self.services("input_policy") if hasattr(self, "services") else None
        if policy:
            try:
                report["efficiency"] = policy.metrics(report)
            except Exception:
                logging.getLogger(__name__).exception("用量统计不可用")
        profiler = self.services("run_profiler") if hasattr(self, "services") else None
        if profiler:
            try:
                report["profile"] = profiler.summarize(report, archive=archive)
            except Exception:
                logging.getLogger(__name__).exception("性能统计不可用")
        packed = await asyncio.to_thread(pack, turn) if turn.changes else None
        async with self.lock:
            if self.path and self.path != ":memory:" and turn.after:
                rows = await self.db.execute_fetchall(
                    "SELECT count(*),coalesce(sum(length(checkpoint)),0) FROM checkpoints "
                    "WHERE thread_id=? AND checkpoint_ns='' AND checkpoint_id>? AND checkpoint_id<=?",
                    (turn.thread_id, turn.before, turn.after),
                )
                report["checkpoints"], report["checkpoint_bytes"] = rows[0]
            try:
                if turn.status == "pending" and turn.after:
                    await self.db.execute(
                        "INSERT OR REPLACE INTO resume_budget VALUES(?,?)",
                        (turn.thread_id, json.dumps(turn.continuation())),
                    )
                elif turn.status in ("done", "limited", "partial"):
                    await self.db.execute(
                        "DELETE FROM resume_budget WHERE thread_id=?", (turn.thread_id,)
                    )
                if turn.guidance and turn.status in ("error", "limited", "done", "partial"):
                    try:
                        await self._evaluate(turn, report)
                    except Exception:
                        logging.getLogger(__name__).exception("跳过不可用的策略对照")
                if (
                    turn.guidance
                    and not report.get("guidance_disabled")
                    and turn.status in ("error", "limited")
                ):
                    previous = await self.db.execute_fetchall(
                        "SELECT report FROM runs WHERE thread_id=? ORDER BY rowid DESC LIMIT 2",
                        (turn.thread_id,),
                    )
                    if len(previous) == 2 and all(
                        record["guidance"] == turn.guidance
                        and record["status"] in ("error", "limited")
                        for record in (json.loads(row[0]) for row in previous)
                    ):
                        cursor = await self.db.execute(
                            "UPDATE run_guidance SET enabled=0 WHERE thread_id=? AND enabled=1 AND advice=?",
                            (turn.thread_id, turn.guidance),
                        )
                        report["guidance_disabled"] = cursor.rowcount > 0
                await self.db.execute(
                    "INSERT INTO runs VALUES(?,?,?)", (turn.id, turn.thread_id, json.dumps(report))
                )
                if packed:
                    await self.save_files(packed)
                    await self.trim(turn.thread_id)
                await self.db.execute(
                    "DELETE FROM runs WHERE thread_id=? AND coalesce(json_extract(report,'$.pinned'),0)=0 "
                    "AND NOT EXISTS (SELECT 1 FROM run_files f WHERE f.run_id=runs.id AND f.decision='') AND rowid NOT IN "
                    "(SELECT rowid FROM runs WHERE thread_id=? ORDER BY rowid DESC LIMIT 100)",
                    (turn.thread_id, turn.thread_id),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise

        if (
            turn.final
            and turn.after
            and self.path
            and str(self.path) != ":memory:"
            and not turn.final.next
            and not turn.final.interrupts
            and not turn.pending
        ):
            try:
                await self.warm_history(turn)
            except Exception:
                logging.getLogger(__name__).exception("历史预热失败，读取时将重建")

    async def list(self, thread_id):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT report FROM runs WHERE thread_id=? ORDER BY rowid DESC", (thread_id,)
            )
            files = await self.db.execute_fetchall(
                "SELECT f.run_id,f.path,f.decision FROM run_files f JOIN runs r ON r.id=f.run_id "
                "WHERE r.thread_id=?",
                (thread_id,),
            )
        reports = [json.loads(row[0]) for row in rows]
        by_id = {r["id"]: r for r in reports}
        for key, path, decision in files:
            by_id[key].setdefault("files", []).append(dict(path=path, decision=decision))
        return reports

    async def detail(self, thread_id, key):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT report FROM runs WHERE thread_id=? AND id=?", (thread_id, key)
            )
            if not rows:
                raise InvalidInput("找不到本轮记录")
            files = await self.db.execute_fetchall(
                "SELECT path,decision FROM run_files WHERE run_id=?", (key,)
            )
        return dict(json.loads(rows[0][0]), files=[dict(path=p, decision=d) for p, d in files])

    async def diff(self, thread_id, key):
        async with self.reader() as db:
            rows = await self.files(thread_id, key, db)

        def render():
            def text(blob):
                return redact_secrets((blob or b"").decode("utf8", "replace"))

            return [
                dict(
                    path=path,
                    created=before is None,
                    decision=decision,
                    diff=build_diff(text(before), text(after)),
                )
                for path, before, after, decision in rows
            ]

        return await asyncio.to_thread(render)

    async def decide(self, thread_id, key, path, action, workspace):
        from app.agent.tools.changes import workspace_writer

        async with workspace_writer(workspace):
            task = asyncio.create_task(self._decide(thread_id, key, path, action, workspace))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise

    async def _decide(self, thread_id, key, path, action, workspace):
        from app.agent.tools.changes import restore

        if action in ("pin", "unpin"):
            async with self.lock:
                cur = await self.db.execute(
                    "UPDATE runs SET report=json_set(report,'$.pinned',?) WHERE thread_id=? AND id=?",
                    (int(action == "pin"), thread_id, key),
                )
                await self.db.commit()
                return cur.rowcount
        if action == "undo_task":
            return await self._undo_task(thread_id, key, workspace)
        async with self.lock:
            record = await self.db.execute_fetchall(
                "SELECT report FROM runs WHERE thread_id=? AND id=?", (thread_id, key)
            )
            if not record or json.loads(record[0][0]).get("workspace") != str(workspace):
                raise InvalidInput("找不到运行记录或工作区已变更")
            rows = [
                row
                for row in await self.files(thread_id, key)
                if not row[3] and (path is None or row[0] == path)
            ]
            if not rows:
                raise InvalidInput("没有待处理的变更")
        if action == "undo":
            await asyncio.to_thread(restore, workspace, rows)
        elif action != "accept":
            raise InvalidInput("未知的变更操作")
        async with self.lock:
            await self.db.executemany(
                "UPDATE run_files SET decision=? WHERE run_id=? AND path=?",
                [(action, key, row[0]) for row in rows],
            )
            await self.db.commit()
            return len(rows)

    async def _undo_task(self, thread_id, key, workspace):
        from app.agent.tools.changes import restore

        report = await self.detail(thread_id, key)
        if not report.get("task_id"):
            raise InvalidInput("此记录缺少任务编号")
        grouped = {}
        updates = []
        async with self.reader() as db:
            ids = await db.execute_fetchall(
                "SELECT id,json_extract(report,'$.workspace') FROM runs WHERE thread_id=? AND json_extract(report,'$.task_id')=? ORDER BY rowid",
                (thread_id, report["task_id"]),
            )
            for run_id, root in ids:
                if root != str(workspace):
                    raise InvalidInput("任务工作区已变更")
                for path, before, after, decision in await self.files(thread_id, run_id, db):
                    if decision:
                        raise InvalidInput("部分文件已经处理，请按回合撤销")
                    if path in grouped and grouped[path][2] != before:
                        raise InvalidInput("中间版本不连续，保留当前文件")
                    original = grouped[path][1] if path in grouped else before
                    grouped[path] = (path, original, after, "")
                    updates.append((run_id, path))
        if not grouped:
            raise InvalidInput("没有待处理的变更")
        await asyncio.to_thread(restore, workspace, list(grouped.values()))
        async with self.lock:
            await self.db.executemany(
                "UPDATE run_files SET decision='undo' WHERE run_id=? AND path=?", updates
            )
            await self.db.commit()
        return len(grouped)

    async def guidance(self, thread_id):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT advice FROM run_guidance WHERE thread_id=? AND enabled=1", (thread_id,)
            )
            return rows[0][0] if rows else ""

    async def record_trial(self, thread, advice, report):
        async with self.lock:
            try:
                await self.db.execute(
                    "INSERT INTO skill_tests(thread,advice,report) VALUES(?,?,?)",
                    (thread, advice, json.dumps(report, ensure_ascii=False)),
                )
                await self.db.execute(
                    """DELETE FROM skill_tests WHERE thread=? AND rowid NOT IN
                    (SELECT rowid FROM skill_tests WHERE thread=? ORDER BY rowid DESC LIMIT 20)""",
                    (thread, thread),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise

    async def trial_versions(self, thread):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT advice,report,checked FROM skill_tests WHERE thread=? ORDER BY rowid DESC",
                (thread,),
            )
        return [dict(advice=a, checked=t, **json.loads(raw)) for a, raw, t in rows]

    async def prior_guidance(self, thread_id):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT advice FROM prior_guidance WHERE thread_id=?", (thread_id,)
            )
            return rows[0][0] if rows else ""

    async def set_guidance(self, thread_id, advice):
        async with self.lock:
            await self.db.execute(
                """INSERT OR REPLACE INTO prior_guidance
                SELECT thread_id,advice FROM run_guidance WHERE thread_id=? AND enabled=1 AND advice<>?""",
                (thread_id, advice),
            )
            await self.db.execute(
                "DELETE FROM prior_guidance WHERE thread_id=? AND advice=?", (thread_id, advice)
            )
            await self.db.execute(
                "INSERT OR REPLACE INTO advice_windows SELECT ?,coalesce(max(rowid),0) FROM runs WHERE thread_id=?",
                (thread_id, thread_id),
            )
            await self.db.execute(
                "INSERT OR REPLACE INTO run_guidance VALUES (?,?,?)",
                (thread_id, advice, bool(advice)),
            )
            await self.db.commit()

    async def delete(self, thread_id):
        async with self.lock:
            await self.forget_thread(thread_id)
            await self.db.execute("DELETE FROM skill_tests WHERE thread=?", (thread_id,))
            await self.db.execute("DELETE FROM prior_guidance WHERE thread_id=?", (thread_id,))
            await self.db.execute("DELETE FROM advice_windows WHERE thread_id=?", (thread_id,))
            await self.db.execute("DELETE FROM resume_budget WHERE thread_id=?", (thread_id,))
            await self.db.execute("DELETE FROM run_guidance WHERE thread_id=?", (thread_id,))
            await self.db.execute("DELETE FROM runs WHERE thread_id=?", (thread_id,))
            await self.db.commit()
