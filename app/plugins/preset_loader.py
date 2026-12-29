"""只加载随包声明的预置插件，避免在源码目录自动执行任意新文件。"""

import importlib
import logging
import os

logger = logging.getLogger(__name__)
PRESETS = (
    "context_manager",
    "team_planner",
    "failover",
    "automation",
    "syntax",
    "knowledge",
    "experiments",
)


async def install(ctx):
    disabled = {s.strip() for s in os.getenv("R_AGENT_DISABLE_PRESETS", "").split(",")}
    for name in PRESETS:
        if "*" in disabled or name in disabled or "preset/" + name in disabled:
            continue
        path = "app.plugins.presets." + name
        try:
            module = importlib.import_module(path)
            await ctx.plugin(module.plugin, getattr(module, "default_config", lambda: None)())
        except ModuleNotFoundError as exc:
            if exc.name not in (path, "app.plugins.presets"):
                logger.exception("预置插件 %s 的依赖缺失", name)
        except Exception:
            logger.exception("跳过无法装载的预置插件 %s", name)
