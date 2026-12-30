"""随包插件生命周期。只允许启动时声明的模块，变更限定在空闲边界。"""

import asyncio
import importlib
import importlib.util
import logging
import os
from dataclasses import dataclass

from app.common.exceptions import InvalidInput

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Contract:
    service: str = ""
    methods: tuple = ()
    tools: tuple = ()
    version: int = 1

    def validate(self, ctx):
        if self.service:
            obj = ctx.get(self.service)
            if obj is None or any(not callable(getattr(obj, m, None)) for m in self.methods):
                raise InvalidInput("服务不可用或缺少可选依赖")
        if self.tools and not set(self.tools).issubset(ctx.get("tools").names()):
            raise InvalidInput("未提供声明的工具")


class Manager:
    def __init__(self, ctx, contracts):
        self.ctx = ctx
        self.contracts = contracts
        self.active = {}
        self.errors = {}
        self.lock = asyncio.Lock()
        disabled = {
            s.strip().removeprefix("preset/")
            for s in os.getenv("R_AGENT_DISABLE_PRESETS", "").split(",")
        }
        self.blocked = set(contracts) if "*" in disabled else disabled

    def rows(self):
        result = []
        for name, contract in self.contracts.items():
            item = self.active.get(name)
            reason = self.errors.get(name, "")
            if name in self.blocked:
                reason = "配置已禁用"
            if item:
                state = item[0].state.name
                reason = (
                    " · ".join(filter(None, [contract.service, *contract.tools]))
                    + f" v{contract.version}"
                )
            else:
                state = "已停用"
            result.append(
                dict(
                    name="preset/" + name,
                    preset=name,
                    source="预置",
                    state=state,
                    reason=reason,
                    locked=name in self.blocked,
                    requires=list(item[1].get("inject", ())) if item else [],
                )
            )
        if active := self.ctx.get("plugin_policy"):
            q = active.quotas.snapshot()
            denied = q["rejected"]
            result.append(
                dict(
                    name="第三方工具配额",
                    source="内置",
                    state="ACTIVE",
                    locked=True,
                    reason=(
                        f"{active.mode} · 常驻 {q['peers']}/{q['max_peers']} · 并发 {q['calls']}/{q['max_calls']}"
                        f" · 每来源 {q['per_source']} · 拒绝次数（进程/总并发/来源）"
                        f" {denied.get('process', 0)}/{denied.get('global', 0)}/{denied.get('source', 0)}"
                    ),
                )
            )
        if catalog := self.ctx.get("lookup_catalog"):
            result.extend(catalog.rows())
        return result

    def require_idle(self):
        chat = self.ctx.get("chat")
        driver = self.ctx.get("flow_driver")
        if (chat and (chat.active or chat.maintenance)) or getattr(driver, "active", None):
            raise InvalidInput("请等待当前回合及自动流程结束")

    async def package(self, name, revision, install):
        async with self.lock:
            self.require_idle()
            catalog = self.ctx.get("lookup_catalog")
            if not catalog:
                raise InvalidInput("本地市场未启用")
            await catalog.change(name, revision, install)

    def read(self, name, reload=False):
        path = "app.plugins.presets." + name
        module = importlib.import_module(path)
        if reload:
            # 新命名空间执行，避免原实现的函数全局变量在回滚前被改写。
            spec = module.__spec__
            source = getattr(spec.loader, "get_source", lambda _: None)(path)
            if source is not None:
                module = importlib.util.module_from_spec(spec)
                exec(compile(source, spec.origin, "exec"), module.__dict__)
        definition = module.plugin
        if getattr(module, "CONTRACT_VERSION", 1) != self.contracts[name].version:
            raise InvalidInput("预置插件契约版本不兼容")
        if not callable(definition.get("apply")):
            raise InvalidInput("插件缺少 apply 入口")
        return definition, getattr(module, "default_config", lambda: None)()

    async def attach(self, name, definition, config):
        fiber = self.ctx.plugin(definition, config)
        try:
            await fiber
            if fiber.state.name != "ACTIVE":
                raise InvalidInput("缺少依赖服务 " + ",".join(fiber.missing_services()))
            self.contracts[name].validate(self.ctx)
        except BaseException:
            await self.detach(fiber)
            raise
        self.active[name] = (fiber, definition, config)
        self.errors.pop(name, None)

    @staticmethod
    async def detach(fiber):
        handle = fiber.dispose()
        if handle is not None:
            await handle

    async def start(self):
        for name in self.contracts:
            if name in self.blocked:
                continue
            try:
                await self.attach(name, *self.read(name))
            except Exception as exc:
                self.errors[name] = (
                    str(exc) if isinstance(exc, InvalidInput) else type(exc).__name__
                )
                logger.warning("跳过预置插件 %s (%s)", name, self.errors[name])

    async def change(self, name, action):
        async with self.lock:
            if (
                name not in self.contracts
                or name in self.blocked
                or action not in ("enable", "disable", "reload")
            ):
                raise InvalidInput("插件不存在、被配置禁用或动作不受支持")
            self.require_idle()
            old = self.active.get(name)
            if (action == "enable" and old) or (action == "disable" and not old):
                return
            try:
                if action != "disable":
                    candidate = self.read(name, True)
                if old:
                    self.active.pop(name)
                    await self.detach(old[0])
                if action != "disable":
                    await self.attach(name, *candidate)
            except Exception as exc:
                if old and name not in self.active:
                    await self.attach(name, *old[1:])
                raise InvalidInput("预置插件切换失败，请检查实现与依赖") from exc


def plugin_for(contracts):
    async def apply(ctx):
        manager = Manager(ctx, contracts)
        ctx.provide("preset_manager", manager)
        await manager.start()

    return dict(name="builtin/preset_manager", apply=apply)
