"""优先保留近期工具结果，已恢复、最新交换和错误结果不自动裁剪。"""

import os

from app.agent.compaction.policy import rough_tokens


class InputPolicy:
    def prepare(self, turn, tools, messages, window):
        # 工具集相同时固定顺序。变更工具定义仍由原绑定逻辑重新识别。
        ordered = sorted(tools, key=lambda t: t.name)
        if turn.review or "recall_result" not in turn.inventory:
            return ordered, messages, 0
        try:
            limit = int(os.getenv("R_AGENT_RESULT_TOKENS", "-1"))
        except ValueError:
            limit = -1
        if limit == 0:
            return ordered, messages, 0
        if limit < 0:
            limit = max(1024, window // 4)
        output = list(messages)
        remaining = limit
        reduced = 0
        latest = True
        for i in range(len(output) - 1, -1, -1):
            m = output[i]
            if m.type != "tool":
                latest = False
                continue
            if not isinstance(m.content, str):
                continue
            size = rough_tokens(m.content)
            ref = m.tool_call_id
            if (
                not latest
                and size > remaining
                and len(m.content) > 512
                and ref not in turn.restored
                and m.status != "error"
                and m.name != "recall_result"
            ):
                text = f"历史工具结果已收起，使用 recall_result 引用 {ref} 查看原文。"
                if len(text) < len(m.content):
                    turn.outputs.setdefault(ref, m.content)
                    output[i] = m.model_copy(update={"content": text})
                    reduced += 1
                    size = rough_tokens(text)
            remaining = max(0, remaining - size)
        return ordered, output, reduced

    def metrics(self, report):
        models = [s for s in report["spans"] if s["kind"] == "model"]
        tokens = sum(s.get("input_tokens", 0) for s in models)
        cached = sum(min(s.get("cached_tokens", 0), s.get("input_tokens", 0)) for s in models)
        return dict(
            input_tokens=tokens,
            cached_tokens=cached,
            hit_ratio=round(cached / tokens, 4) if tokens else None,
            reduced_results=sum(c.get("reduced_results", 0) for c in report["context_usage"]),
            success_cost=report.get("task_cost") if report["status"] == "done" else None,
        )


def apply(ctx):
    ctx.provide("input_policy", InputPolicy())


plugin = dict(name="preset/context_budget", apply=apply)
