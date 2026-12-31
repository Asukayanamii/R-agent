"""工程视图的只读投影。按任务取末次报告，不读取完整会话正文。"""

import json


async def overview(center, root):
    flows = await center.dev.list(root)
    items = []
    for f in flows:
        plan = f.get("plan", {})
        items.append(
            dict(
                goal=f["goal"][:250],
                phase=f["phase"],
                status=f["status"],
                job=f.get("job"),
                tree=f.get("tree", "")[:12],
                merged=f.get("merged", "")[:12],
                index=plan.get("index"),
                upstream=plan.get("upstream", []),
                role=plan.get("role", ""),
                group=plan.get("team", "")[:8],
                verdict=f.get("verdict", ""),
                repairs=f.get("repairs", 0),
            )
        )
    jobs = await center.rows(
        "SELECT id AS job,status,substr(goal,1,180) AS goal FROM jobs WHERE root=? ORDER BY rowid DESC LIMIT 20",
        root,
    )
    items.extend(dict(row, phase="job", upstream=[]) for row in jobs)
    runs = center.service.runs
    keys = [item["job"] for item in items if item["job"]]
    async with runs.lock:
        rows = await runs.db.execute_fetchall(
            """SELECT thread_id,report FROM runs WHERE rowid IN (
            SELECT max(rowid) FROM runs WHERE thread_id IN (SELECT value FROM json_each(?)) GROUP BY thread_id)""",
            (json.dumps(keys),),
        )
    reports = dict(rows)
    for item in items:
        if data := reports.get(item["job"]):
            r = json.loads(data)
            usage = (r.get("context_usage") or [{}])[-1]
            item.update(
                ms=r.get("duration_ms"),
                cost=r.get("task_cost"),
                tokens=r.get("task_tokens"),
                window=usage.get("window"),
                estimated=sum(usage.get("estimated", {}).values()),
                tools=[
                    dict(name=s["name"], ok=s.get("ok"), ms=s.get("duration_ms"))
                    for s in r.get("spans", [])
                    if s.get("kind") == "tool"
                ][-6:],
            )
    ops = center.services("operations")
    pending = await ops.pending(root) if ops else []
    return dict(root=root, board=items, pending=pending, budget=await center.ledger.report(root))
