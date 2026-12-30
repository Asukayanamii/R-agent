"""builtin/outproc：**出进程插件**的桥（形状与决策见 `docs/出进程插件设计.md`）。

它不是"装配时装载的内置插件"（不在 `container.py` 的清单里），而是**被插件发现器复用的桥**：
每个 `<名字>.plugin.json` 声明装载成一个独立 fiber，它的 `apply` 就是这里的 `attach`——
启动外部系统、握手、把外部工具注册进 `Toolbox`，卸载时按 fiber 的 effect 逆序收尾。

三条纪律在这里落地（设计稿 §5）：

1. **远程调用不进检查点**：外部工具必须是"输入 JSON → 文本回执"，它的状态不在我们的图里；
2. **副作用不可逆，所以必须过闸**：装载要过来源信任（进清单才装载），执行要过调用级审批
   （外部工具**默认**进审批名单——它不受路径沙箱约束，与 `bash` 同类）；
3. **保底在宿主侧做**：输出在入站处截断（说清丢了多少），密钥遮蔽由工具执行层统一兜
   （`tool_calls.invoke_call`，外部系统绕不过去）。

**熔断**：同一来源连续失败到阈值后，它的工具**保留注册但拒绝执行**，理由里点名到来源。
刻意的偏离：片段熔断是"整条片段停用"（结构变了，图里本来就看得见），而工具的名字是模型的
选择空间——突然消失只会得到一句"未知工具"，比"这个能力在，但当前不可用，因为……"更难诊断。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool

from app.plugins.builtin.plugin_policy import policy
from app.plugins.builtin.execution import grant

from app.agent.runtime import current_workspace
from app.agent.tools.common import MAX_BYTES, clip_bytes, fail, redact_secrets
from app.plugins.builtin.outproc.client import PROTOCOL, ExternalError, StdioClient
from app.plugins.builtin.outproc.declaration import Declaration, build_args_schema

CIRCUIT_THRESHOLD = 3
"""同一来源连续失败几次算"熔断"（与片段熔断的阈值同量级）。"""

LIVE: dict[str, 'Source'] = {}
"""当前活着的外部来源，键是声明文件的唯一键。

存在的理由是**可观测**：外部进程是黑盒，出问题时至少要能回答"它还活着吗、挂在哪一次"。
测试也用它断言"卸载之后没有孤儿进程"。
"""


@dataclass
class Source:
    """一个外部来源的运行时状态。"""

    key: str
    source_id: str
    client: StdioClient | None = None
    tools: list[str] = field(default_factory=list)
    failures: int = 0
    """连续失败次数（一次成功就清零）。"""
    last_error: str = ''
    broken: bool = False


async def attach(ctx: Any, declaration: Declaration, config: Any = None) -> None:
    """装载一个出进程插件：起进程 → 握手 → 声明 → 注册工具 → 登记收尾。

    任何一步失败都在这里抛出去（发现器会按文件名点名、不装载），并且**不留半个进程**。
    """
    active = policy(ctx)
    active.require("stdio")
    grant(declaration.source_id, declaration.scope or _workspace())
    release = active.quotas.reserve()
    try:
        ctx.cleanup(release, f'outproc:quota:{declaration.key}')
        await _attach(ctx, declaration, active.quotas)
    except BaseException:
        release()
        raise


async def _attach(ctx, declaration, quotas):
    if ctx.get('approvals') is None:
        raise ExternalError('外部工具需要 approvals 服务')
    source = Source(key=declaration.key, source_id=declaration.source_id)
    client = StdioClient(
        declaration.command,
        declaration.args,
        cwd=declaration.cwd or (declaration.path.parent if declaration.path else None),
        env=declaration.env,
        timeout=min(declaration.timeout, quotas.seconds),
        label=declaration.source_id,
        mcp=declaration.protocol == 'mcp',
    )
    await client.start()
    try:
        if client.mcp:
            inventory = await _mcp_inventory(client)
        else:
            info = await client.call('hello', {'protocol': PROTOCOL, 'host': 'r-agent'})
            if not isinstance(info, dict) or info.get('protocol') != PROTOCOL:
                raise ExternalError(f'外部系统协议不匹配，期望 {PROTOCOL}')
            inventory = await client.call('declare')
        tools = [_build_tool(ctx, declaration, source, spec) for spec in _declared_tools(inventory)]
        if len({t.name for t in tools}) != len(tools) or any(ctx.tools.get(t.name) for t in tools):
            raise ExternalError('外部工具名重复，请更换插件 id')
    except BaseException:
        await client.aclose()  # 半截失败也要收干净：不许留下一个没人管的子进程
        raise

    source.client = client
    LIVE[declaration.key] = source

    ctx.cleanup(lambda: _shutdown(source), f'outproc:{declaration.key}')
    for tool in tools:
        ctx.tools.register(tool)
        source.tools.append(tool.name)
        _require_approval(ctx, tool.name)

    ctx.logger.info(
        '外部来源已就绪：%s（%s），工具 %d 个：%s',
        declaration.source_id,
        declaration.command,
        len(source.tools),
        '、'.join(name.split('__', 1)[1] for name in source.tools) or '（无）',
    )


async def _mcp_inventory(client):
    version = '2025-06-18'
    hello = await client.call('initialize', {'protocolVersion':version, 'capabilities':{},
                                             'clientInfo':{'name':'r-agent','version':'1.0'}})
    if hello.get('protocolVersion') not in (version, '2025-03-26', '2024-11-05'):
        raise ExternalError('MCP 协议版本不兼容')
    await client.initialized()
    params, tools = {}, []
    for _ in range(32):
        page = await client.call('tools/list', params)
        if not isinstance(page.get('tools'), list):
            raise ExternalError('MCP 工具清单应为数组')
        if len(tools) + len(page['tools']) > 128:
            raise ExternalError("单个来源最多注册 128 个工具")
        for spec in page['tools']:
            if not isinstance(spec, dict) or not isinstance(spec.get('name'), str):
                raise ExternalError('MCP 工具缺少名称')
            schema = spec.get('inputSchema')
            if not isinstance(schema, dict) or schema.get('type') != 'object':
                raise ExternalError(f"MCP 工具 {spec['name']} 的 inputSchema 必须是对象类型")
            tools.append({**spec, 'description': spec.get('description') or spec['name']})
        if not page.get('nextCursor'):
            return {'tools': tools}
        params = {'cursor': page['nextCursor']}
    raise ExternalError('MCP 工具列表分页过多')


def _declared_tools(inventory: Any) -> list[dict]:
    """外部系统 `declare` 回来的工具清单：坏形状的点名拒绝，不静默丢。"""
    raw = (inventory or {}).get('tools') if isinstance(inventory, dict) else None
    if raw is not None and (not isinstance(raw, list) or len(raw) > 128):
        raise ExternalError("单个来源需提供不超过 128 项的工具数组")
    specs: list[dict] = []
    for item in raw or []:
        if not isinstance(item, dict) or not str(item.get('name') or '').strip():
            raise ExternalError(f'外部系统声明的工具缺 name：{item!r}')
        if not str(item.get('description') or '').strip():
            # 与技能那条规则同源：没有描述就无法判断"什么时候该用它"，宁可不装载
            raise ExternalError(f'外部工具 {item["name"]!r} 没有 description，无法判断何时该用它')
        specs.append(item)
    return specs


def _require_approval(ctx: Any, name: str) -> None:
    """外部工具默认进审批名单；撤销函数**由调用方登记**成自己的 effect（与沙箱同一约定）。"""
    approvals = ctx.get('approvals')
    if approvals is None or not hasattr(approvals, 'require'):
        return
    ctx.cleanup(approvals.require(name), f'outproc:approval:{name}')


def _build_tool(ctx: Any, declaration: Declaration, source: 'Source', spec: dict) -> Any:
    """把一个外部工具包成 LangChain 工具：参数 schema 来自声明，执行走协议。"""
    local_name = str(spec['name']).strip()
    name = f'{declaration.source_id}__{local_name}'
    method = f'tool.{local_name}'
    schema = (spec['inputSchema'] if declaration.protocol == 'mcp'
              else build_args_schema(name, spec.get('parameters')))
    description = f'{spec["description"].strip()}（外部工具，来源 {declaration.source_id}）'

    quotas = policy(ctx).quotas

    async def invoke(**kwargs: Any) -> str:
        grant(declaration.source_id, _workspace(), local_name)
        with quotas.lease("stdio:" + declaration.source_id):
            return await execute(**kwargs)

    async def execute(**kwargs: Any) -> str:
        if declaration.scope and os.path.normcase(str(Path(_workspace()).resolve())) != declaration.scope:
            fail('该外部工具仅允许在其授权工作区调用')
        if source.broken:
            fail(
                f'来源 {declaration.source_id} 已熔断：连续 {CIRCUIT_THRESHOLD} 次失败，'
                f'最后一次是「{source.last_error}」。重载这个插件（或改它的声明文件）可恢复。'
            )
        client = source.client
        if client is None:
            fail(f'来源 {declaration.source_id} 已经不在了（连接被收回）。')
        try:
            if client.mcp:
                response = await client.call('tools/call', {'name': local_name, 'arguments': kwargs})
                result = response.get('structuredContent')
                if result is None:
                    result = '\n'.join(c['text'] for c in response.get('content', []) if c.get('type') == 'text')
                if response.get('isError'):
                    raise ExternalError(str(result)[:2000])
            else:
                result = await client.call(method, params=kwargs, context={'workspace': _workspace()})
        except ExternalError as error:
            reason = redact_secrets(str(error))
            _note_failure(ctx, declaration, source, reason)
            fail(f'外部工具 {name} 执行失败：{reason}')
        source.failures = 0
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        clipped, dropped = clip_bytes(redact_secrets(text), MAX_BYTES)
        if dropped:
            # 截断必须说清丢了多少：不说的话模型会反复调同一个工具（既有教训）
            return f'{clipped}\n（输出超出上限，后面 {dropped} 字节没给）'
        return clipped

    return StructuredTool.from_function(
        coroutine=invoke,
        name=name,
        description=description,
        args_schema=schema,
        metadata={"external": True, "scope": declaration.scope},
    )


def _note_failure(ctx: Any, declaration: Declaration, source: 'Source', reason: str) -> None:
    source.failures += 1
    source.last_error = reason
    if source.failures >= CIRCUIT_THRESHOLD and not source.broken:
        source.broken = True
        ctx.logger.warn(
            '外部来源 %s 连续 %d 次失败，已熔断（工具保留但拒绝执行）：%s',
            declaration.source_id,
            CIRCUIT_THRESHOLD,
            reason,
        )


def _workspace() -> str:
    """这次调用所在的工作区（与沙箱同一个 ContextVar），给外部系统当上下文。"""
    try:
        return str(current_workspace.get() or '')
    except LookupError:
        return ''


async def _shutdown(source: 'Source') -> None:
    """卸载收尾：停进程（关 stdin → 等 → 杀树），再从 LIVE 里摘掉。

    返回可等待对象——`await fiber.dispose()` 会等它跑完，所以卸载返回时进程已经收干净。
    """
    try:
        if source.client is not None:
            await source.client.aclose()
    finally:
        if LIVE.get(source.key) is source:
            LIVE.pop(source.key, None)
