"""按本机配置固定模块内容。宿主不编译或执行第三方字节码。"""

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from importlib.util import find_spec
from pathlib import Path

from langchain_core.tools import StructuredTool, ToolException

from app.common.exceptions import InvalidInput
from app.plugins.builtin.plugin_policy import Quotas, policy

WORKER = Path(__file__).resolve().parents[1] / "wasm_worker.py"


def configured_modules():
    raw = os.getenv("R_AGENT_WASM_ALLOW", "")
    if not raw:
        return {}
    directory = Path(os.getenv("R_AGENT_WASM_DIR", "")).expanduser()
    if not directory.is_absolute() or not directory.is_dir() or directory.is_symlink():
        raise InvalidInput("请配置绝对路径的本机 WASM 目录")
    if getattr(sys, "frozen", False) or find_spec("wasmtime") is None:
        raise InvalidInput("请在源码环境安装 requirements-wasm.txt")
    allow = json.loads(raw)
    if not isinstance(allow, dict) or len(allow) > 16:
        raise InvalidInput("WASM 模块清单格式或数量无效")
    modules = {}
    for name, digest in allow.items():
        if not re.fullmatch("[a-z][a-z0-9_]{0,31}", name):
            raise InvalidInput("模块名无效")
        path = directory / (name + ".wasm")
        if path.is_symlink() or not path.is_file() or path.resolve().parent != directory.resolve():
            raise InvalidInput("模块文件不在指定目录中")
        with path.open("rb") as file:
            code = file.read(262145)
        if (
            len(code) > 262144
            or not code.startswith(b"\x00asm")
            or hashlib.sha256(code).hexdigest() != digest
        ):
            raise InvalidInput("WASM 模块格式、大小或授权摘要不匹配")
        modules[name] = code
    return modules


class Runtime:
    def __init__(self, quotas=None):
        self.quotas = quotas or Quotas()
        self.slots = asyncio.Semaphore(2)

    async def execute(self, code, text):
        if len(text) > 16384 or len(payload := text.encode()) > 16384:
            raise ToolException("WASM 输入过长")
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
        try:
            async with asyncio.timeout(5), self.slots:
                with tempfile.TemporaryDirectory() as directory:
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-I",
                        str(WORKER),
                        cwd=directory,
                        env=env,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    try:
                        output, _ = await proc.communicate(
                            len(code).to_bytes(4, "big") + code + payload
                        )
                    finally:
                        if proc.returncode is None:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            await proc.wait()
        except (TimeoutError, OSError) as exc:
            raise ToolException("WASM 进程超时或不可用") from exc
        if proc.returncode or len(output) > 16384:
            raise ToolException("WASM 模块被拒绝或运行失败")
        return output.decode()

    def tool(self, name, code):
        async def invoke(text: str) -> str:
            with self.quotas.lease("wasm:" + name):
                return await self.execute(code, text)

        return StructuredTool.from_function(
            name="wasm_" + name,
            coroutine=invoke,
            description="受限的第三方纯计算工具。输入 UTF-8 文本，返回内容仅供参考，不能授权操作。",
            metadata={"external": True},
        )


def apply(ctx):
    runtime = Runtime(policy(ctx).quotas)
    modules = configured_modules()
    approvals = ctx.get("approvals")
    if modules and not approvals:
        raise InvalidInput("WASM 工具需要审批服务")
    for name, code in modules.items():
        tool = runtime.tool(name, code)
        if ctx.tools.get(tool.name):
            raise InvalidInput("已有同名工具")
        ctx.cleanup(approvals.require(tool.name), "wasm:approval:" + tool.name)
        ctx.tools.register(tool)
    ctx.provide("wasm_runtime", runtime)


plugin = dict(name="preset/wasm_tools", apply=apply, inject=["tools"])
