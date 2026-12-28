"""builtin/approvals：可选插件——服务 ``approvals``：哪些工具执行前要人工确认。

原来的模块级 `APPROVAL_REQUIRED` 变成这里的插件配置（``{"required": [...]}``）。
它是**收紧类**能力：名单在每次执行时现取，改名单即时生效（§4.3）——
与"放宽类走回合边界"相对，安全闸门晚一步都可能出事。

名单还能**在运行期被插件追加**（`require()`）：出进程插件（`builtin/outproc`）用它把
外部工具默认变成"每次执行先确认"——外部系统不受路径沙箱约束，与 `bash` 同类，
闸门只能落在审批这一层。
"""

from __future__ import annotations

from typing import Any, Callable

from app.kernel import Schema, Service

PLUGIN_ID = 'builtin/approvals'


class Config(Schema):
    required = Schema.array(Schema.string()).default([]).description('需要人工确认的工具名')


class Approvals(Service):
    """服务 ``approvals``：审批名单。"""

    def __init__(self, ctx: Any, config: Any = None) -> None:
        super().__init__(ctx, 'approvals')
        options = dict(config or {})
        self.required: set[str] = set(options.get('required') or ())

    def requires(self, name: str) -> bool:
        return name in self.required

    def require(self, name: str) -> Callable[[], None]:
        """把一个工具加进审批名单，**返回撤销函数**（由调用方登记成自己的 effect）。

        撤销函数交给调用方持有：这样它挂在调用方的 fiber 上，调用方卸载时名单一起收回。
        （反过来让服务自己登记 effect 会落成**服务属主**的 effect——来源卸了、名单还留着，
        这条在本项目的插件内核里踩过，见 LESSONS。）
        """
        if name in self.required:
            return lambda: None
        self.required.add(name)
        return lambda: self.required.discard(name)


def apply(ctx: Any, config: Any = None) -> None:
    approvals = Approvals(ctx, config)
    if approvals.required:
        ctx.logger.info('审批策略已就绪：需要确认的工具 %s', '、'.join(sorted(approvals.required)))
    else:
        ctx.logger.info('审批策略已就绪：无（工具执行不弹确认）')


plugin = {
    'apply': apply,
    'name': PLUGIN_ID,
    'Config': Config,
}
