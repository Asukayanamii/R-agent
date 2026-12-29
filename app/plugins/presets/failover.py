"""只有无输出、可重试的自动选路请求允许显式故障切换。"""

import os

from app.agent.policy import exhausted, guard, model_id


def fallback(turn, current, routes, size):
    name = os.getenv("AGENT_MODEL_FALLBACK", "").strip()
    other = routes.get(name) if name in {"main", "fast", "deep"} else None
    if (
        turn.route != "auto"
        or turn.review
        or not turn.can_fallback
        or not other
        or model_id(other) == model_id(current)
        or exhausted(turn)
        or guard(turn, other, size)
    ):
        return None
    return other


def apply(ctx):
    ctx.provide("model_fallback", fallback)


plugin = dict(name="preset/failover", apply=apply)
