"""完成后再派发下一次，失败、取消和中断不补跑。"""

from time import time


async def follow(center, key):
    rows = await center.rows(
        """SELECT j.root,j.goal,j.route,p.* FROM job_plans p
        JOIN jobs j ON j.id=p.job WHERE job=? AND j.status='done' AND step<total""",
        key,
    )
    if not rows:
        return
    item = rows[0]
    await center.enqueue(
        item["root"],
        item["goal"],
        time() + item["delay"] * 60,
        item["route"],
        minutes=item["minutes"],
        delay=item["delay"],
        step=item["step"] + 1,
        total=item["total"],
    )


def apply(ctx):
    ctx.provide("follow_job", follow)


plugin = dict(name="preset/schedule", apply=apply)
