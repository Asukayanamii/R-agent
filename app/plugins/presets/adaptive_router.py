"""只对已配置的 auto 路由进行有界调整。历史正常结束不能证明答案正确。"""

from statistics import median

from app.agent.policy import guard, model_id, quote


class Router:
    def outcomes(self, records):
        seen = set()
        data = {}
        for r in records:
            key = r.get("task_id")
            if not key or key in seen:
                continue
            seen.add(key)
            if r.get("status") not in ("done", "partial", "limited", "error"):
                continue
            names = {s["name"] for s in r.get("spans", []) if s.get("kind") == "model"}
            if len(names) != 1:
                continue
            name = names.pop()
            data.setdefault(name, []).append((r["status"] == "done", r.get("task_cost")))
        return data

    def select(self, turn, choices, scores, size, preferred):
        options = []
        for route, model in choices.items():
            if guard(turn, model, size):
                continue
            name = model_id(model)
            history = turn.route_outcomes.get(name, [])
            costs = [c for _, c in history if c is not None]
            rate = (sum(int(ok) for ok, _ in history) + 2) / (len(history) + 4)
            estimate = quote(model, size)
            timings = turn.performance.get(name, [])
            options.append(
                dict(
                    route=route,
                    score=scores[route],
                    samples=len(history),
                    completion=round(rate, 3),
                    estimated_cost=estimate,
                    median_cost=median(costs) if costs else None,
                    latency_ms=median([ms for _, ms, _ in timings]) if timings else None,
                )
            )
        if not options:
            return None
        priced = [o["estimated_cost"] for o in options if o["estimated_cost"] is not None]
        for o in options:
            if o["samples"] >= 4:
                o["score"] += 4 * (o["completion"] - 0.5)
            if len(priced) == len(options) and max(priced) > 0:
                o["score"] -= 0.6 * o["estimated_cost"] / max(priced)
            if preferred == "deep" and o["route"] == "fast":
                o["score"] -= 1
            o["score"] = round(o["score"], 4)
        if turn.context_usage:
            turn.context_usage[-1]["routes"] = options
        return max(options, key=lambda o: o["score"])["route"]


def apply(ctx):
    ctx.provide("adaptive_router", Router())


plugin = dict(name="preset/adaptive_router", apply=apply)
