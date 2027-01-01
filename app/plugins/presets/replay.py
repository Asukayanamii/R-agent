from app.agent.tools.common import redact_secrets
from app.common.exceptions import InvalidInput


class Replay:
    async def read(self, chat, thread, key, offset):
        run = await chat.runs.detail(thread, key)
        runner = chat.services("runner")
        if not run.get("checkpoint") or not hasattr(runner, "history_at"):
            raise InvalidInput("没有可回放的检查点")
        if await chat._scope_workspace(thread) != run["workspace"]:
            raise InvalidInput("当前目录与历史记录不同")
        history = await runner.history_at(thread, run["checkpoint"], run["workspace"])
        end = max(0, len(history.messages) - offset)
        start = max(0, end - 20)
        return dict(
            messages=[
                dict(role=m.role, content=redact_secrets(str(m.content))[:2500])
                for m in history.messages[start:end]
            ],
            older=offset + 20 if start else None,
            count=len(history.messages),
            plan=run.get("work_plan", {}),
            files=run["files"],
            graph=run.get("graph"),
        )


def apply(ctx):
    ctx.provide("replay", Replay())


plugin = dict(name="preset/replay", apply=apply)
