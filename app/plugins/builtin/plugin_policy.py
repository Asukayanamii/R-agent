"""在任何第三方入口运行前确定本进程的装载策略。"""

import os
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock

from langchain_core.tools import ToolException

from app.harness.fragment import StructureError


def limit(key, default, maximum):
    try:
        return max(1, min(maximum, int(os.getenv("R_AGENT_PLUGIN_" + key, str(default)))))
    except ValueError:
        return default


class Quotas:
    """一个应用实例内共享。同步市场查询也从线程池参与计数。"""

    def __init__(self):
        self.lock = Lock()
        self.max_peers = limit("PEERS", 16, 64)
        self.max_calls = limit("CALLS", 16, 128)
        self.per_source = limit("SOURCE_CALLS", 4, 32)
        self.seconds = limit("TIMEOUT", 120, 300)
        self.calls = Counter()
        self.rejected = Counter()
        self.peers = 0

    def reserve(self):
        with self.lock:
            if self.peers >= self.max_peers:
                self.rejected["process"] += 1
                raise StructureError("PLUGIN_POLICY", "常驻外部进程数达到上限")
            self.peers += 1
        released = False

        def release():
            nonlocal released
            with self.lock:
                if not released:
                    released = True
                    self.peers -= 1

        return release

    @contextmanager
    def lease(self, source):
        with self.lock:
            if self.calls[source] >= self.per_source:
                self.rejected["source"] += 1
                raise ToolException("该插件来源的并发已达上限")
            if self.calls.total() >= self.max_calls:
                self.rejected["global"] += 1
                raise ToolException("第三方工具总并发已达上限")
            self.calls[source] += 1
        try:
            yield
        finally:
            with self.lock:
                self.calls[source] -= 1
                if not self.calls[source]:
                    del self.calls[source]

    def snapshot(self):
        with self.lock:
            return dict(
                peers=self.peers,
                max_peers=self.max_peers,
                calls=self.calls.total(),
                max_calls=self.max_calls,
                per_source=self.per_source,
                seconds=self.seconds,
                rejected=dict(self.rejected),
            )


@dataclass(frozen=True)
class PluginPolicy:
    mode: str
    quotas: Quotas = field(default_factory=Quotas, compare=False)

    def require(self, kind):
        if self.mode == "trusted" or (self.mode == "stdio" and kind == "stdio"):
            return
        raise StructureError("PLUGIN_POLICY", f"当前插件策略禁止 {kind} 入口")


def configured():
    mode = os.getenv("R_AGENT_PLUGIN_POLICY", "trusted").strip().lower()
    return PluginPolicy(mode if mode in {"trusted", "stdio", "isolated"} else "isolated")


def policy(ctx):
    return ctx.get("plugin_policy") or configured()


def apply(ctx):
    active = configured()
    ctx.provide("plugin_policy", active)
    ctx.logger.info("第三方插件装载策略 %s", active.mode)


plugin = dict(name="builtin/plugin_policy", apply=apply)
