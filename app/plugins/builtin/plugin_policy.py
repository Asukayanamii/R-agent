"""在任何第三方入口运行前确定本进程的装载策略。"""

import os
from dataclasses import dataclass

from app.harness.fragment import StructureError


@dataclass(frozen=True)
class PluginPolicy:
    mode: str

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
