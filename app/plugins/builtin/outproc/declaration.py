"""`.plugin.json` 的形状：解析、装载口校验、参数 schema 映射。

**为什么校验必须在装载口**：声明写错（缺 command、type 不认识）如果等到第一次调用才炸，
那时人已经在对话里了，报错还长得像"工具坏了"。照 `.json` 片段那条约定办——
**坏文件挡在装载口、按文件名点名**，别让它进装配。

失败用 `StructureError`（与片段的校验同一个出口），所以日志与发现器的报告不用特判。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, create_model

from app.harness.fragment import StructureError

SUFFIX = '.plugin.json'
"""出进程插件的声明文件后缀（与纯片段声明 `.json`、可编程插件 `.py` 并列）。"""

PROTOCOL = 'plugin:v1'
ABILITIES = ('tools',)
"""这一版认的能力位。**不认识的能力位忽略而不是报错**——与事件协议同一条规则：
新增能力不该让老宿主拒绝装载。"""

_SCALARS: dict[str, Any] = {
    'string': str,
    'integer': int,
    'number': float,
    'boolean': bool,
}
_OBJECT = dict[str, Any]


@dataclass
class ToolSpec:
    """一个外部工具在声明里长什么样。"""

    name: str
    description: str
    parameters: dict[str, dict] = field(default_factory=dict)


@dataclass
class Declaration:
    """一份 `.plugin.json` 的解析结果。"""

    key: str
    """运行期唯一键：`<作用域>:<文件名>`。同一份声明在两个工作区各跑一份也不打架。"""

    source_id: str
    """工具名前缀与点名用的名字（声明里的 `id`）。"""

    command: str
    protocol: str = PROTOCOL
    scope: str = ""
    args: list[str] = field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = 120.0
    abilities: tuple[str, ...] = ()
    tools: list[ToolSpec] = field(default_factory=list)
    path: Path | None = None


def parse(payload: Any, *, path: Path, scope: str = '') -> Declaration:
    """把一份声明解析成一个声明对象；任何形状问题都在这里**点名拒绝**。

    `path` 是 keyword-only：这个函数要同时吃「内容」与「它来自哪个文件」，两个参数
    类型只差一层（都是对象），位置传参会**静默换位**——换位后报出来的是
    `'dict' object has no attribute 'name'` 这种和真因毫不相干的错。
    """
    if not isinstance(payload, dict):
        raise StructureError('DECL_OUTPROC', f'{path.name}：顶层要是一个对象')

    source_id = str(payload.get('id') or '').strip()
    if not source_id:
        raise StructureError('DECL_OUTPROC', f'{path.name}：缺 id（工具名前缀与点名都用它）')

    protocol = str(payload.get('protocol') or PROTOCOL)
    if protocol not in (PROTOCOL, 'mcp'):
        raise StructureError(
            'DECL_OUTPROC',
            f'{path.name}：协议版本 {protocol!r} 不认识（支持 {PROTOCOL} 和 mcp）',
        )

    launch = payload.get('launch')
    if not isinstance(launch, dict):
        raise StructureError('DECL_OUTPROC', f'{path.name}：缺 launch（本地子进程用这一块描述）')
    transport = str(launch.get('transport') or 'stdio')
    if transport != 'stdio':
        # HTTP 传输按设计后置：说清楚，别让人以为配错了
        raise StructureError(
            'DECL_OUTPROC',
            f'{path.name}：transport={transport!r} 还没实现（这一版只支持 stdio）',
        )
    command = str(launch.get('command') or '').strip()
    if not command:
        raise StructureError('DECL_OUTPROC', f'{path.name}：launch 里缺 command')

    if not isinstance(launch.get('args', []), list) or not isinstance(launch.get('env', {}), dict):
        raise StructureError('DECL_OUTPROC', f'{path.name} 请将 args 写成数组、env 写成对象')
    args = [str(item) for item in (launch.get('args') or [])]
    env = {str(k): str(v) for k, v in (launch.get('env') or {}).items()}
    cwd = str(launch['cwd']) if launch.get('cwd') else None

    try:
        timeout = float(payload.get('timeout_ms', 120_000)) / 1000.0
    except (TypeError, ValueError, OverflowError) as exc:
        raise StructureError('DECL_OUTPROC', f'{path.name} 的 timeout_ms 无效') from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise StructureError('DECL_OUTPROC', f'{path.name}：timeout_ms 必须为正数')

    abilities = tuple(str(item) for item in (payload.get('abilities') or ()))
    # 不认识的能力位忽略：声明可以说自己还会做别的，宿主只取自己懂的那部分
    tools = _parse_tools(payload.get('tools'), path)

    return Declaration(
        key=f'{scope or "global"}:{path.name}',
        source_id=source_id,
        command=command,
        protocol=protocol,
        scope=scope,
        args=args,
        cwd=cwd,
        env=env,
        timeout=timeout,
        abilities=abilities,
        tools=tools,
        path=path,
    )


def _parse_tools(raw: Any, path: Path) -> list[ToolSpec]:
    """本地声明式工具（可选）。

    声明里可以直接写工具的形状——但**这一版只认"外部系统自己报上来的那份"**：
    声明里写 `tools` 会让"声明与实现"出现两个真相，所以写在这里的工具不装载，只提示。
    留着这一支是为了让形状可见：将来要支持"纯声明式工具"（宿主代跑）时从这里长。
    """
    if raw in (None, [], ()):
        return []
    raise StructureError(
        'DECL_OUTPROC',
        f'{path.name}：这一版工具清单由外部系统在 `declare` 时给出，声明文件里不要写 tools'
        f'（两边都写就会出现两个真相）',
    )


def build_args_schema(tool_name: str, parameters: dict[str, dict] | None) -> type[BaseModel]:
    """把声明里的标量参数映射成 pydantic 模型（工具 schema 要精确，模型才不会瞎猜）。

    v1 支持 string / integer / number / boolean / array（元素为标量）/ object 六种；
    不认识就**在装载口拒绝**，别让模型对着一个它看不懂的 schema 猜参数。
    """
    fields: dict[str, Any] = {}
    for key, spec in (parameters or {}).items():
        if not isinstance(spec, dict):
            raise StructureError('DECL_OUTPROC', f'工具 {tool_name} 的参数 {key!r} 要是一个对象')
        raw_type = str(spec.get('type') or 'string')
        if raw_type == 'array':
            inner = str((spec.get('items') or {}).get('type') or 'string')
            item_type = _SCALARS.get(inner)
            if item_type is None:
                raise StructureError(
                    'DECL_OUTPROC', f'工具 {tool_name} 的参数 {key!r}：数组元素类型 {inner!r} 不支持'
                )
            annotation: Any = list[item_type]  # type: ignore[valid-type]
        elif raw_type == 'object':
            annotation = _OBJECT
        else:
            annotation = _SCALARS.get(raw_type)
            if annotation is None:
                raise StructureError(
                    'DECL_OUTPROC',
                    f'工具 {tool_name} 的参数 {key!r}：type={raw_type!r} 不支持'
                    f'（v1 只有 {"/".join([*_SCALARS, "array", "object"])}）',
                )
        description = str(spec.get('description') or '')
        if bool(spec.get('required', True)):
            fields[key] = (annotation, Field(..., description=description))
        else:
            fields[key] = (annotation | None, Field(None, description=description))  # type: ignore[operator]
    return create_model(f'{tool_name}_args', **fields)
