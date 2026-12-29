"""本机任务生命周期、开发流程和审查规则。"""

from .task_center import TaskCenter


async def apply(ctx):
    center = TaskCenter(ctx.get("chat"))
    await center.start()
    ctx.cleanup(center.stop, "tasks.stop")
    ctx.provide("task_center", center)
    ctx.provide("budget", center.ledger)


plugin = dict(name="builtin/tasks", apply=apply, inject=["chat"])
