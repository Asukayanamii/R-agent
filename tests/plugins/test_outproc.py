"""builtin/outproc：出进程插件的桥（对应设计稿 §9 的 L1）。

判据：
- 声明文件（`.plugin.json`）装载成一个**独立 fiber**：外部工具注册进 `Toolbox`，
  卸载即注销——"注册即 effect"对出进程来源同样成立；
- 调用走**真实执行路径**（`tool_calls.invoke_call`）：失败是带 `status=error` 的**回执**、
  不是异常，所以会话继续；回执里点名到来源；
- 工作区随调用上下文过去（外部系统才知道自己在哪个项目里干活）；
- 外部系统崩了/超时了：**熔断**——连续失败到阈值后工具保留注册但拒绝执行，理由写明来源；
- 卸载之后**没有孤儿进程**（关 stdin → 等 → 杀树），审批名单也跟着收回。

外部系统用**一个 Python 小程序**（写在 tmp_path 里）而不是 Node：测试要自洽，
本仓库的测试环境保证有 Python；"非 Python 生态同样能接"由 P0 探针（Node 服务）作为证据。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.agent.tool_calls import invoke_call
from app.kernel import Context
from app.plugins.builtin import approvals as approvals_plugin
from app.plugins.builtin import outproc
from app.plugins.builtin import toolbox as toolbox_plugin
from app.plugins.discover import PluginDiscovery

pytestmark = pytest.mark.anyio

SERVICE = '''"""探针式的最小外部系统：plugin:v1 over stdio（测试专用，写在 tmp_path 里）。"""

import json
import os
import sys


def send(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


TOOLS = [
    {
        "name": "echo",
        "description": "回显参数与本次调用的工作区",
        "parameters": {"text": {"type": "string", "description": "要说的话"}},
    },
    {"name": "fail", "description": "故意失败（量宿主侧怎么收）", "parameters": {}},
    {"name": "die", "description": "直接退出进程（量崩溃识别）", "parameters": {}},
]

print("demo external system ready", file=sys.stderr)

while True:
    line = sys.stdin.readline()
    if not line:
        break
    frame = json.loads(line)
    method = frame.get("method")
    request_id = frame.get("id")

    if method == "hello":
        send({"id": request_id, "ok": True, "data": {"protocol": "plugin:v1", "id": "demo"}})
    elif method == "declare":
        send({"id": request_id, "ok": True, "data": {"tools": TOOLS}})
    elif method == "tool.echo":
        params = frame.get("params") or {}
        context = frame.get("context") or {}
        send(
            {
                "id": request_id,
                "ok": True,
                "data": {
                    "text": params.get("text"),
                    "workspace": context.get("workspace"),
                    "cwd": os.getcwd(),
                },
            }
        )
    elif method == "tool.fail":
        send({"id": request_id, "ok": False, "error": "故意失败：外部系统自己的原因"})
    elif method == "tool.die":
        sys.exit(1)
    else:
        send({"id": request_id, "ok": False, "error": "unknown method: " + str(method)})
'''


def _alive(pid: int) -> bool:
    """进程还活着吗。Windows 上**不能**用 `os.kill(pid, 0)`——那会直接把它终止掉。"""
    if sys.platform == 'win32':
        out = subprocess.run(
            ['tasklist', '/FI', f'PID eq {pid}', '/NH', '/FO', 'CSV'],
            capture_output=True,
            text=True,
            errors='replace',
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _write_library(tmp_path: Path, payload: dict | None = None) -> tuple[Path, Path]:
    """建一个全局库目录：外部系统 + 它的声明文件。返回 (库目录, 外部系统脚本)。"""
    library = tmp_path / 'lib'
    library.mkdir(exist_ok=True)
    service = tmp_path / 'demo_service.py'
    service.write_text(SERVICE, encoding='utf-8')

    declaration = {
        'id': 'demo',
        'protocol': 'plugin:v1',
        'launch': {
            'transport': 'stdio',
            'command': sys.executable,
            'args': [str(service)],
            # 外部系统是"另一个进程"：它的 stdout 编码要显式钉住，不然中文回帧会死在 GBK 上
            'env': {'PYTHONIOENCODING': 'utf-8'},
        },
        # 不认识的能力位必须被忽略（与事件协议同一条规则），不该因此装载失败
        'abilities': ['tools', 'telemetry'],
    }
    declaration.update(payload or {})
    (library / 'demo.plugin.json').write_text(
        json.dumps(declaration, ensure_ascii=False), encoding='utf-8'
    )
    return library, service


_CREATED: list[PluginDiscovery] = []


@pytest.fixture(autouse=True)
async def _dispose_after_test():
    """每个用例结束后收干净：出进程来源是**真进程**，测试之间不许留。"""
    yield
    while _CREATED:
        await _CREATED.pop().dispose()


async def _compose(library: Path) -> tuple[Context, PluginDiscovery]:
    """真装配：toolbox 提供 tools 服务、approvals 给审批名单，发现器扫这个库。"""
    ctx = Context()
    await ctx.plugin(toolbox_plugin.plugin, essential=True)
    await ctx.plugin(approvals_plugin.plugin, {'required': []})
    discovery = PluginDiscovery(ctx, global_dir=library, watch=False)
    _CREATED.append(discovery)
    return ctx, discovery


async def test_declaration_loads_as_fiber_and_registers_tools(tmp_path):
    library, _ = _write_library(tmp_path)
    ctx, discovery = await _compose(library)

    report = await discovery.scan()

    assert report.failed == [], report.failed
    assert report.loaded and 'demo.plugin.json' in report.loaded[0]
    tools = ctx.get('tools')
    assert 'demo__echo' in tools.names() and 'demo__fail' in tools.names()
    # 外部工具默认进审批名单：它不受路径沙箱约束，闸门只能落在审批这一层
    assert ctx.get('approvals').requires('demo__echo') is True

    await discovery.dispose()

    assert 'demo__echo' not in tools.names()          # 注册即 effect
    assert ctx.get('approvals').requires('demo__echo') is False   # 名单随来源一起收回
    assert outproc.LIVE == {}


async def test_tool_call_round_trip_carries_workspace(tmp_path):
    library, _ = _write_library(tmp_path)
    ctx, discovery = await _compose(library)
    await discovery.scan()
    tools = ctx.get('tools')

    from app.agent.runtime import current_workspace

    token = current_workspace.set(tmp_path)
    try:
        message = await invoke_call(
            {'name': 'demo__echo', 'args': {'text': '你好，外部世界'}, 'id': 'c1'},
            {},
            {},
            tools,
        )
    finally:
        current_workspace.reset(token)

    assert message.status == 'success'
    payload = json.loads(message.content)
    assert payload['text'] == '你好，外部世界'          # 中文往返无损
    assert payload['workspace'] == str(tmp_path)        # 工作区随上下文过去
    assert payload['cwd'] == str(library)               # 外部系统的工作目录 = 声明文件所在目录


async def test_failures_are_receipts_and_trip_the_circuit(tmp_path):
    library, _ = _write_library(tmp_path)
    ctx, discovery = await _compose(library)
    await discovery.scan()
    tools = ctx.get('tools')

    # 三轮失败：每一轮都是**回执**（status=error），不是异常——会话照旧继续
    for _ in range(outproc.CIRCUIT_THRESHOLD):
        failed = await invoke_call(
            {'name': 'demo__fail', 'args': {}, 'id': 'c'}, {}, {}, tools
        )
        assert failed.status == 'error'
        assert '故意失败' in failed.content        # 错误原文，不翻译

    broken = await invoke_call({'name': 'demo__fail', 'args': {}, 'id': 'c4'}, {}, {}, tools)
    assert broken.status == 'error'
    assert '熔断' in broken.content and 'demo' in broken.content   # 点名到来源


async def test_crashed_source_fails_cleanly(tmp_path):
    library, _ = _write_library(tmp_path)
    ctx, discovery = await _compose(library)
    await discovery.scan()
    tools = ctx.get('tools')

    died = await invoke_call({'name': 'demo__die', 'args': {}, 'id': 'c1'}, {}, {}, tools)

    assert died.status == 'error'
    assert 'exit=1' in died.content or '已退出' in died.content   # 崩溃给的是确定信号

    # 会话继续：后续调用照样是一条失败回执
    again = await invoke_call(
        {'name': 'demo__echo', 'args': {'text': 'x'}, 'id': 'c2'}, {}, {}, tools
    )
    assert again.status == 'error'


async def test_bad_declaration_is_rejected_at_the_load_gate(tmp_path):
    library, _ = _write_library(tmp_path, {'launch': {'transport': 'http', 'url': 'http://127.0.0.1:9/p'}})
    ctx, discovery = await _compose(library)

    report = await discovery.scan()

    assert report.loaded == []
    assert report.failed and 'DECL_OUTPROC' in report.failed[0][1]
    assert 'demo__echo' not in ctx.get('tools').names()
    assert outproc.LIVE == {}          # 装载失败不留半个进程


async def test_dispose_stops_the_process_without_orphans(tmp_path):
    library, _ = _write_library(tmp_path)
    ctx, discovery = await _compose(library)
    await discovery.scan()

    source = next(iter(outproc.LIVE.values()))
    pid = source.client.proc.pid
    assert _alive(pid)

    await discovery.dispose()

    assert source.client.proc.returncode is not None   # 优雅退出：关 stdin 就够（实测 7 ms 量级）
    assert not _alive(pid)                             # 没有孤儿进程
    assert outproc.LIVE == {}
