"""单个请求的运行记录。明文参数和文件原文都不进事件或指标。"""

import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from time import monotonic
from typing import Any
from uuid import uuid4


@dataclass
class Turn:
    thread_id: str
    route: str = "auto"
    guidance: str = ""
    memory: str = ""
    gate: Any = None
    review: bool = False
    finish_reason: str = ""
    workspace: str = ""
    index_path: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    start: float = field(default_factory=monotonic)
    status: str = "running"
    first_text_ms: int | None = None
    spans: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    graph: str = ""
    before: str = ""
    appended: dict[int, str] | None = field(default_factory=dict)  # 纯追加的原始位置与消息 ID
    after: str = ""
    initial: Any = None
    final: Any = None
    pending: bool | None = None
    changes: dict = field(default_factory=dict)
    active: dict = field(default_factory=dict)
    repeats: int = 0
    seen: set = field(default_factory=set)
    last_batch: str = ""
    consecutive: int = 0
    reason: str = ""
    work_plan: dict = field(default_factory=lambda: {"steps": [], "revisions": []})
    task_id: str = field(default_factory=lambda: uuid4().hex)
    previous_calls: int = 0
    partial: bool = False
    calls: int = 0
    model_name: str = ""
    spent: float = 0
    unpriced: bool = False
    routing: str = ""
    performance: dict = field(default_factory=dict)
    route_outcomes: dict = field(default_factory=dict)
    router: Any = None
    tool_errors: int = 0
    tokens: int = 0
    extra_tools: list = field(default_factory=list)
    inventory: dict = field(default_factory=dict)
    budget: Any = None
    fallback: Any = None
    can_fallback: bool = False
    projector: Any = None
    journal: Any = None
    shards: dict = field(default_factory=dict)
    protected: set = field(default_factory=set)
    restored: set = field(default_factory=set)
    outputs: dict = field(default_factory=dict)
    schemas: dict = field(default_factory=dict)
    text_counts: dict = field(default_factory=dict)
    counted_chars: int = 0
    context_usage: list = field(default_factory=list)
    static: dict = field(default_factory=dict)
    bindings: dict = field(default_factory=dict)

    def continuation(self):
        return {key: getattr(self, key) for key in (
            "task_id", "work_plan", "route", "calls", "tokens", "last_batch", "consecutive", "partial", "extra_tools", "spent", "unpriced", "tool_errors")}

    def restore(self, saved):
        for key in self.continuation():
            if key in saved:
                setattr(self, key, saved[key])
        self.previous_calls = self.calls

    def ms(self):
        return round((monotonic() - self.start) * 1000)

    def begin(self, key, kind, name):
        span = dict(kind=kind, name=name, start_ms=self.ms())
        self.spans.append(span)
        self.active[key] = span

    def end(self, key, ok=True, **extra):
        span = self.active.pop(key, None)
        if span is not None:
            span.update(duration_ms=self.ms() - span["start_ms"], ok=ok, **extra)

    def observe(self, event):
        kind, data = event.type, event.data
        if kind == "text_delta" and self.first_text_ms is None:
            self.first_text_ms = self.ms()
        elif kind == "tool_start":
            self.begin(data.id, "tool", data.name)
            if data.name == "bash" and str(data.args.get("command", "")).lstrip().startswith(
                "git "
            ):
                self.active[data.id]["git"] = True
            signature = signature_of((data.name, data.args))
            self.repeats += int(signature in self.seen)
            self.seen.add(signature)
        elif kind == "tool_end":
            self.tool_errors += int(not data.ok)
            self.end(data.id, data.ok)
        elif kind == "interrupt":
            self.status = "pending"
        elif kind == "error":
            self.status = "error"
        elif kind == "message_end":
            self.finish_reason = data.finish_reason
            self.usage = data.usage.model_dump()
            if self.finish_reason in {"length","content_filter"} or (self.review and self.finish_reason != "stop"):
                self.partial = True
            if self.status == "running":
                self.status = "limited" if self.reason else "partial" if self.partial else "done"

    def report(self):
        for key in list(self.active):
            self.end(key, False)
        from app.agent.policy import estimate_cost

        return dict(
            id=self.id,
            workspace=self.workspace,
            estimated_cost=estimate_cost(self.spans),
            guidance=self.guidance,
            thread_id=self.thread_id,
            at=self.at,
            route=self.route, routing=self.routing,
            task_cost=None if self.unpriced else round(self.spent,8),
            status=self.status,
            finish_reason=self.finish_reason,
            reason=self.reason,
            graph=self.graph,
            checkpoint=self.after,
            duration_ms=self.ms(),
            first_text_ms=self.first_text_ms,
            repeats=self.repeats,
            usage=self.usage,
            spans=self.spans,
            context_usage=self.context_usage,
            model_calls=self.calls - self.previous_calls,
            work_plan=self.work_plan,
            task_id=self.task_id, task_calls=self.calls, task_tokens=self.tokens,
        )


def signature_of(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


current_turn: ContextVar[Turn | None] = ContextVar("current_turn", default=None)

async def wait_if_paused():
    turn = current_turn.get()
    if turn and turn.gate is not None:
        await turn.gate.wait()
