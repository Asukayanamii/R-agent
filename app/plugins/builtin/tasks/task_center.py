"""本机单实例队列。运行态由会话驱动，不代替用户回答审批。"""

import asyncio
import json
import logging
import os
from contextlib import aclosing
from pathlib import Path
from time import time
from uuid import uuid4

import aiosqlite

from app.common.config import PROJECT_ROOT
from app.common.exceptions import InvalidInput

logger = logging.getLogger(__name__)


def root_of(value):
    path = Path(value or PROJECT_ROOT).expanduser().resolve()
    if not path.is_dir():
        raise InvalidInput("工作区不存在")
    return os.path.normcase(str(path))


class TaskCenter:
    def __init__(self, service):
        self.service = service
        self.services = getattr(service, "services", lambda name: None)
        self.revision = 0
        self.changed = asyncio.Event()
        self.closed = False
        self.gates = {}
        self.busy_roots = {}
        self.running = {}
        self.wake = asyncio.Event()

    async def start(self):
        self.db = await aiosqlite.connect(
            self.service.runs.path or ":memory:", isolation_level=None, timeout=10
        )
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript("""
        CREATE TABLE IF NOT EXISTS project_notes(
            id TEXT PRIMARY KEY,root TEXT,category TEXT,body TEXT,enabled INTEGER);
        CREATE INDEX IF NOT EXISTS notes_root ON project_notes(root);
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY,root TEXT,goal TEXT,due REAL,status TEXT,route TEXT,created REAL);
        CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status,due);
        CREATE TABLE IF NOT EXISTS job_plans(job TEXT PRIMARY KEY,step INTEGER,total INTEGER,delay INTEGER,minutes INTEGER);
        CREATE TRIGGER IF NOT EXISTS forget_plan AFTER DELETE ON jobs
            BEGIN DELETE FROM job_plans WHERE job=old.id; END;
        CREATE TABLE IF NOT EXISTS worker_lease(job TEXT PRIMARY KEY,expires REAL);
        UPDATE jobs SET status='interrupted' WHERE status IN ('running','paused');
        """)
        columns = {r["name"] for r in await self.rows("PRAGMA table_info(project_notes)")}
        for column in ("source", "fingerprint"):
            if column not in columns:
                await self.db.execute(
                    f"ALTER TABLE project_notes ADD COLUMN {column} TEXT DEFAULT ''"
                )
        from .budget import Ledger
        from .development import Development

        self.ledger = Ledger(self)
        self.dev = Development(self)
        await self.dev.setup()
        await self.ledger.setup()
        loop = asyncio.get_running_loop()

        def notify():
            loop.call_soon_threadsafe(self.notify)

        await self.db.create_function("task_change", 0, notify)
        for table in ("jobs", "project_notes", "flows", "reviews"):
            for op in ("INSERT", "UPDATE", "DELETE"):
                await self.db.execute(f"""CREATE TEMP TRIGGER changed_{table}_{op}
                    AFTER {op} ON {table} BEGIN SELECT task_change(); END""")
        self.next_check = 0
        self.worker = asyncio.create_task(self.schedule())

    def notify(self):
        self.revision += 1
        self.changed.set()
        self.changed = asyncio.Event()

    async def events(self):
        seen = -1
        while not self.closed:
            if seen != self.revision:
                await asyncio.sleep(0.12)
                seen = self.revision
                yield f"data: {seen}\n\n"
            else:
                try:
                    await asyncio.wait_for(self.changed.wait(), 15)
                except TimeoutError:
                    yield ": ping\n\n"

    async def stop(self):
        if self.closed:
            return
        self.closed = True
        self.notify()
        if driver := self.services("flow_driver"):
            await driver.close()
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
        tasks = list(self.running.values())
        for child in tasks:
            child.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.db.close()

    async def rows(self, query, *args):
        return [dict(r) for r in await self.db.execute_fetchall(query, args)]

    async def overview(self, workspace, view=""):
        root = root_of(workspace)
        if view == "recipes":
            engine = self.services("workflows")
            return dict(
                root=root,
                available=bool(engine),
                recipes=await engine.list(self, root) if engine else [],
            )
        if view == "board":
            from .board import overview

            return await overview(self, root)
        result = {"root": root}
        if view in ("", "flows"):
            result["flows"] = await self.dev.list(root)
            alternatives = self.services("alternatives")
            result["alternatives"] = bool(alternatives)
            if alternatives:
                alternatives.compare(result["flows"])
            result["planning"] = bool(self.services("team_planner"))
            if trials := self.services("policy_trials"):
                result["outcomes"] = await trials.workflows(self, root)
            if driver := self.services("flow_driver"):
                for flow in result["flows"]:
                    flow["automation"] = driver.state(flow["id"])
        if view in ("", "notes"):
            result["notes"] = await self.rows(
                "SELECT * FROM project_notes WHERE root=? ORDER BY rowid DESC", root
            )
            result["note_evidence"] = bool(self.services("note_evidence"))
            await self.check_notes(root, result["notes"])
        if view in ("", "jobs"):
            result["scheduling"] = bool(self.services("follow_job"))
            result["budget"] = await self.ledger.report(root)
            columns = (
                "id,root,substr(goal,1,500) AS goal,due,status,route,created" if view else "jobs.*"
            )
            result["jobs"] = await self.rows(
                f"SELECT {columns},p.step,p.total,p.delay,p.minutes FROM jobs LEFT JOIN job_plans p ON p.job=jobs.id WHERE root=? ORDER BY status IN ('queued','held','running','paused','pending') DESC,created DESC LIMIT 100",
                root,
            )
        return result

    async def fingerprint(self, root, source):
        if stamp := self.services("note_evidence"):
            try:
                return await asyncio.to_thread(stamp, root, source)
            except Exception:
                logger.warning("无法验证项目记忆来源")
        return ""

    async def check_notes(self, root, notes):
        stamps = {}
        for note in notes:
            source = note["source"]
            saved = note.pop("fingerprint")
            if source and source not in stamps:
                stamps[source] = await self.fingerprint(root, source)
            note["stale"] = bool(source and (not saved or stamps[source] != saved))

    async def remember(self, workspace, category, body, enabled, key="", source=None):
        root = root_of(workspace)
        if not body.strip():
            raise InvalidInput("请填写记忆内容")
        fingerprint = source
        if source:
            fingerprint = await self.fingerprint(root, source)
            if not fingerprint:
                raise InvalidInput("请启用来源验证插件并选择项目内可读的普通文件（最大 1 MiB）")
        if key:
            changed = await self.db.execute(
                "UPDATE project_notes SET category=?,body=?,enabled=?,source=coalesce(?,source),fingerprint=coalesce(?,fingerprint) WHERE root=? AND id=?",
                (category, body.strip(), enabled, source, fingerprint, root, key),
            )
            if not changed.rowcount:
                raise InvalidInput("该项目中不存在此记忆")
        else:
            key = uuid4().hex
            await self.db.execute(
                "INSERT INTO project_notes(id,root,category,body,enabled,source,fingerprint) VALUES(?,?,?,?,?,?,?)",
                (key, root, category, body.strip(), enabled, source or "", fingerprint or ""),
            )
        return key

    async def prompt(self, workspace):
        notes = await self.rows(
            "SELECT category,body,source,fingerprint FROM project_notes WHERE root=? AND enabled=1 ORDER BY rowid DESC LIMIT 20",
            os.path.normcase(str(Path(workspace).resolve())),
        )
        if notes:
            await self.check_notes(workspace, notes)
        lines = [
            "\n".join(f"[{n['category']}] {n['body']}" for n in notes if not n["stale"])[:4800]
        ]
        for name in ("preferences", "experience"):
            if plugin := self.services(name):
                try:
                    lines.append(await plugin.prompt(self, root_of(workspace)))
                except Exception:
                    logger.exception("忽略不可用的记忆插件 %s", name)
        return "\n".join(filter(None, lines))

    async def enqueue(
        self,
        workspace,
        goal,
        due=0,
        route="auto",
        review=False,
        *,
        step=1,
        total=1,
        delay=60,
        minutes=0,
    ):
        if not goal.strip():
            raise InvalidInput("请填写任务目标")
        key = uuid4().hex
        root = root_of(workspace)
        if total > 1 and not self.services("follow_job"):
            raise InvalidInput("有限次数计划插件未启用")
        if not (1 <= step <= total <= 30 and 1 <= delay <= 10080 and 0 <= minutes <= 1440):
            raise InvalidInput("任务计划参数超出范围")
        if minutes or total > 1:
            await self.db.execute(
                "INSERT INTO job_plans VALUES(?,?,?,?,?)", (key, step, total, delay, minutes)
            )
        if review:
            await self.db.execute("INSERT INTO reviews VALUES(?,'')", (key,))
        await self.db.execute(
            "INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
            (key, root, goal.strip(), due or time(), "queued", route, time()),
        )
        self.wake.set()
        return key

    async def action(self, key, action):
        mappings = {
            "pause": {"queued": "held", "running": "paused"},
            "resume": {"held": "queued", "paused": "running"},
            "cancel": dict.fromkeys(("queued", "held", "paused", "running"), "cancelled"),
        }
        for before, after in mappings.get(action, {}).items():
            changed = await self.db.execute(
                "UPDATE jobs SET status=? WHERE id=? AND status=?", (after, key, before)
            )
            if changed.rowcount:
                if key in self.gates:
                    if action == "pause":
                        self.gates[key].clear()
                    elif action == "resume":
                        self.gates[key].set()
                    else:
                        self.running[key].cancel()
                self.wake.set()
                return after
        raise InvalidInput("当前状态不允许此操作，请刷新后重试")

    async def finish(self, turn):
        if turn.review:
            from .review import verdict

            result = "FIX"
            if turn.status == "done":
                view = await self.service.history(turn.thread_id)
                if view.messages and view.messages[-1].role == "assistant":
                    result = verdict(view.messages[-1].content, turn.finish_reason)
            await self.db.execute(
                "UPDATE reviews SET verdict=? WHERE job=? AND verdict=''", (result, turn.thread_id)
            )
        updated = await self.db.execute(
            """UPDATE jobs SET status=? WHERE id=? AND (
                status IN ('running','paused','pending') OR
                (status='interrupted' AND NOT EXISTS (
                    SELECT 1 FROM job_plans WHERE job=jobs.id AND total>1
                ))
            )""",
            (turn.status, turn.thread_id),
        )

        if updated.rowcount and turn.status == "done":
            if follow := self.services("follow_job"):
                await follow(self, turn.thread_id)

    async def bounded(self, row):
        minutes = row.get("minutes")
        if not minutes:
            return await self.execute(row)
        try:
            async with asyncio.timeout(minutes * 60):
                await self.execute(row)
        except TimeoutError:
            await self.db.execute(
                """UPDATE jobs SET status='timeout' WHERE id=?
                AND status IN ('interrupted','running','paused','cancelled')""",
                (row["id"],),
            )

    async def heartbeat(self):
        """单实例内核，失联任务只标记中断，避免重放已执行操作。"""
        now = time()
        if self.running:
            await self.db.executemany(
                "INSERT OR REPLACE INTO worker_lease VALUES(?,?)",
                [(key, now + 30) for key in self.running],
            )
        await self.db.execute(
            """UPDATE jobs SET status='interrupted'
            WHERE status IN ('running','paused') AND id NOT IN
            (SELECT job FROM worker_lease WHERE expires>?)""",
            (now,),
        )
        await self.db.execute("DELETE FROM worker_lease WHERE expires<=?", (now,))
        self.next_check = now + 10

    async def schedule(self):
        while True:
            self.wake.clear()
            try:
                if time() >= self.next_check:
                    await self.heartbeat()
                    if goals := self.services("goals"):
                        try:
                            await goals.tick(self)
                        except Exception:
                            logger.exception("目标检查失败，继续普通队列")
                engine = self.services("workflows")
                authorized = []
                if engine:
                    try:
                        await engine.tick(self)
                        authorized = engine.authorized()
                    except Exception:
                        logger.exception("工作流调度失败，继续处理普通任务")
                if len(self.running) < 2:
                    rows = await self.rows(
                        """SELECT j.*,p.minutes,w.owner FROM jobs j LEFT JOIN job_plans p ON j.id=p.job
                        LEFT JOIN workflow_jobs w ON w.job=j.id
                        WHERE status='queued' AND due<=? AND root<>? AND (coalesce(total,1)=1 OR ?)
                        AND (w.job IS NULL OR w.owner IN (SELECT value FROM json_each(?)))
                        ORDER BY due,created LIMIT 1""",
                        time(),
                        next(iter(self.busy_roots.values()), ""),
                        bool(self.services("follow_job")),
                        json.dumps(authorized),
                    )
                    if rows:
                        row = rows[0]
                        if row["owner"] and (
                            self.services("workflows") is not engine
                            or row["owner"] not in engine.authorized()
                        ):
                            continue
                        key = row["id"]
                        changed = await self.db.execute(
                            "UPDATE jobs SET status='running' WHERE id=? AND status='queued'",
                            (key,),
                        )
                        if changed.rowcount:
                            self.busy_roots[key] = row["root"]
                            gate = self.gates[key] = asyncio.Event()
                            gate.set()
                            task = self.running[key] = asyncio.create_task(self.bounded(row))
                            task.add_done_callback(lambda t, k=key: self.release(k))
                            continue
                await asyncio.wait_for(self.wake.wait(), timeout=1)
            except TimeoutError:
                pass
            except Exception:
                logger.exception("任务队列读取失败")
                await asyncio.sleep(2)

    def release(self, key):
        self.busy_roots.pop(key, None)
        self.running.pop(key, None)
        self.gates.pop(key, None)
        self.wake.set()

    async def execute(self, row):
        key = row["id"]
        try:
            if root_of(row["root"]) != row["root"]:
                raise InvalidInput("工作区路径已改变")
            await self.service.set_workspace(key, row["root"])
            async with aclosing(self.service.stream(key, row["goal"], row["route"])) as events:
                async for _ in events:
                    pass
        except asyncio.CancelledError:
            await self.db.execute(
                "UPDATE jobs SET status='interrupted' WHERE id=? AND status IN ('running','paused')",
                (key,),
            )
            raise
        except Exception:
            logger.exception("后台任务失败 %s", key)
            await self.db.execute(
                "UPDATE jobs SET status='error' WHERE id=? AND status IN ('running','paused')",
                (key,),
            )
