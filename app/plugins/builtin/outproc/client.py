"""出进程插件的**传输层**：stdio 上的 `plugin:v1` 或 MCP 会话（形状见 §3 的消息表）。

三条硬约束落在这一层，不指望调用方自觉：

- **按 id 关联**：同一来源的多个调用会并发跑（工具节点本来就是并行的），谁的回帧算谁的；
  没有 id 的帧是**越界帧**（事件 / 日志），单独收着，不参与应答匹配。
- **宿主侧超时**：黑洞调用不会挂住整轮——超时即失败，错误里带方法名。
- **收尾**：关 stdin → 有界等待 → 还活着才杀进程树。实测（P0 探针）：守规矩的插件关 stdin 后
  7 ms 自行退出。

**收尾为什么是 async**：等子进程退出必须让事件循环转起来——`Process.returncode` 由循环的
子进程回调更新，用 `time.sleep` 轮询永远读不到它，结果就是"每次都走杀树这条路"，优雅退出白写。
内核的 `Disposer` 支持清理函数返回可等待对象（`await fiber.dispose()` 会等它），所以这里用 async。

**为什么不是 HTTP**：本地插件要的是"无端口、生命周期即进程"（本项目的孤儿进程教训）；
HTTP 传输按设计稿后置，等真有常驻/远端来源时再加，契约不变。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.agent.tools.common import redact_secrets

logger = logging.getLogger(__name__)

PROTOCOL = 'plugin:v1'
"""这一版实现并**冻结**的协议版本；能力位不认识就忽略（与事件协议同一条规则）。"""

MAX_FRAME = 4 * 1024 * 1024
MAX_PENDING = 32
MAX_EVENT = 8192

DEFAULT_TIMEOUT = 120.0
"""单次调用的宿主侧超时（秒）。声明文件可以覆盖（`timeout_ms`）。"""

SHUTDOWN_GRACE = 0.15
"""关 stdin 之后等它自己退的时长。实测守规矩的插件 7 ms 就退了，这里给足余量。"""


class ExternalError(RuntimeError):
    """外部系统这一侧的问题（超时、进程没了、协议帧坏了）——工具层会把它收成"失败"。"""


class StdioClient:
    """一个外部系统的 stdio 会话。一个实例 = 一个子进程 = 一个来源。"""

    def __init__(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        label: str = 'outproc',
        mcp: bool = False,
    ) -> None:
        self.command = command
        self.args = list(args or [])
        self.cwd = str(cwd) if cwd else None
        self.mcp = mcp
        allowed = {'PATH', 'HOME', 'USERPROFILE', 'SYSTEMROOT', 'TEMP', 'TMP', 'APPDATA', 'LOCALAPPDATA'}
        inherited = {k: v for k,v in os.environ.items() if k.upper() in allowed}
        self.env = {**inherited, 'PYTHONIOENCODING': 'utf-8', **(env or {})}
        self.timeout = timeout
        self.label = label
        self.proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._seq = 0
        self._write_lock = asyncio.Lock()
        self._pump: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self.events: list[dict] = []
        """越界帧（没有 id 的事件 / 日志）。留给"插件往宿主推事件"用，这一版只收着。"""

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        argv = [self.command, *self.args]
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                start_new_session=sys.platform != 'win32',
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                limit=MAX_FRAME,
                env=self.env,
            )
        except NotImplementedError as error:
            # Windows 的 SelectorEventLoop 不支持子进程（Proactor 才行）
            raise ExternalError(
                f'当前事件循环不支持子进程，无法启动外部插件 {self.label}：{error}'
            ) from error
        except OSError as error:
            raise ExternalError(f'外部插件起不来 {self.label}（{self.command}）：{error}') from error
        self._pump = asyncio.create_task(self._read_stdout())
        self._stderr = asyncio.create_task(self._read_stderr())

    async def call(self, method: str, params: dict | None = None, *, context: dict | None = None) -> Any:
        """发一次调用并等它的回帧。**并发安全**：多个调用各自认领自己的 id。"""
        if self._pump is not None and self._pump.done():
            raise self._dead_reason()
        if self.proc is None or self.proc.returncode is not None:
            raise ExternalError(f'外部系统已退出（exit={self.exit_code()}）：{self.label}')
        if len(self._pending) >= MAX_PENDING:
            raise ExternalError("外部插件并发调用已达上限")
        self._seq += 1
        request_id = self._seq
        frame: dict[str, Any] = {'id': request_id, 'method': method}
        if self.mcp:
            frame['jsonrpc'] = '2.0'
        if params is not None:
            frame['params'] = params
        if context is not None:
            frame['context'] = context

        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            async with asyncio.timeout(self.timeout):
                await self._write(frame)
                answer = await future
        except asyncio.TimeoutError:
            raise ExternalError(f'调用 {method} 超时（{self.timeout:g}s）：{self.label}') from None

        finally:
            self._pending.pop(request_id, None)

        if self.mcp:
            if answer.get('jsonrpc') != '2.0':
                raise ExternalError('MCP 回执版本无效')
            if 'error' in answer or not isinstance(answer.get('result'), dict):
                raise ExternalError(str(answer.get('error') or 'MCP 缺少 result'))
            return answer['result']
        if not isinstance(answer, dict):
            raise ExternalError(f'调用 {method} 的回帧不是对象：{answer!r}')
        if not answer.get('ok', False):
            raise ExternalError(str(answer.get('error') or f'{method} 失败，且没给原因'))
        return answer.get('data')

    async def initialized(self):
        await asyncio.wait_for(self._write({'jsonrpc':'2.0', 'method':'notifications/initialized'}), self.timeout)

    async def aclose(self) -> None:
        """收尾：取消读循环 → 关 stdin → 有界等待 → 还活着就杀**进程树**。

        顺序照抄成熟客户端的做法，每一步都有实测依据：**先关 stdin**（守规矩的插件 7 ms
        自行退出）→ 等一小会儿 → 不听话的才杀。杀的是 PID 不是进程名——这是本项目的硬规矩
        （按名字杀会连坐别人的进程）。
        """
        # 退出前持续排空管道，避免子进程在 flush 或 wait 期间互相等待。
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), SHUTDOWN_GRACE)
            except asyncio.TimeoutError:
                _kill_tree(proc.pid, self.label)
                await asyncio.wait_for(proc.wait(), 2.0)
        finally:
            # 取消路径也要把子进程收干净（"取消要连子进程一起收"——本项目踩过：
            # 停止之后 sleep 还在后台跑）
            if proc.returncode is None and proc.pid is not None:
                _kill_tree(proc.pid, self.label)
            self._fail_pending(ExternalError(f'外部系统已关闭：{self.label}'))
            readers = [task for task in (self._pump, self._stderr) if task is not None]
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    def exit_code(self) -> int | None:
        return None if self.proc is None else self.proc.returncode

    # ------------------------------------------------------------------ 内部

    async def _write(self, frame: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise ExternalError(f'外部系统还没有 stdin：{self.label}')
        payload = (json.dumps(frame, ensure_ascii=False) + '\n').encode('utf-8')
        if len(payload) > MAX_FRAME:
            raise ExternalError("发往外部插件的消息过大")
        async with self._write_lock:
            try:
                proc.stdin.write(payload)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as error:
                raise ExternalError(f'外部系统已断开（{error}）：{self.label}') from error

    async def _read_stdout(self) -> None:
        """读循环：逐行 JSON。EOF = 对方没了，所有在等的人立刻拿到失败。"""
        assert self.proc is not None and self.proc.stdout is not None
        while True:
            try:
                raw = await self.proc.stdout.readline()
            except ValueError:
                self._fail_pending(ExternalError("外部插件响应超出上限"))
                if self.proc.returncode is None:
                    await asyncio.to_thread(_kill_tree, self.proc.pid, self.label)
                return
            except ConnectionResetError:
                break
            if not raw:
                break
            text = raw.decode('utf-8', 'replace').strip()
            if not text:
                continue
            try:
                frame = json.loads(text)
            except (ValueError, RecursionError):
                logger.warning('外部插件 %s 发了非 JSON 的行：%s', self.label, redact_secrets(text)[:200])
                continue
            if not isinstance(frame, dict):
                continue
            request_id = frame.get('id')
            if request_id is not None and type(request_id) not in (int, str):
                continue
            if self.mcp and 'method' in frame and request_id is not None:
                reply = {'jsonrpc': '2.0', 'id': request_id}
                if frame['method'] == 'ping':
                    reply['result'] = {}
                else:
                    reply['error'] = {'code': -32601, 'message': 'Method not supported'}
                try:
                    await asyncio.wait_for(self._write(reply), self.timeout)
                except (ExternalError, TimeoutError):
                    break
                continue
            if request_id is None:
                if len(raw) > MAX_EVENT:
                    continue
                self.events.append(frame)
                del self.events[:-100]  # 越界帧：事件 / 日志，不参与应答匹配
                continue
            future = self._pending.pop(request_id, None)
            if future is None or future.done():
                # 已经超时走掉的那个调用的迟到回帧：丢掉，别让它炸在别处
                logger.debug('外部插件 %s 的回帧没人认领：id=%s', self.label, request_id)
                continue
            future.set_result(frame)
        # 退出码要等一下才拿得到：EOF 那一刻事件循环还没回收子进程，直接报会写成
        # 「输出流已关闭」，而真因是「exit=1」——错因写不准，人就查错方向
        proc = self.proc
        if proc is not None:
            try:
                await asyncio.wait_for(proc.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
        self._fail_pending(self._dead_reason())

    async def _read_stderr(self) -> None:
        """stderr 是外部系统的兜底日志通道（`log` 帧之外的 print / 堆栈都落这里）。"""
        assert self.proc is not None and self.proc.stderr is not None
        while True:
            try:
                raw = await self.proc.stderr.readline()
            except (ValueError, ConnectionResetError):
                break
            if not raw:
                break
            logger.warning('外部插件 %s stderr：%s', self.label, redact_secrets(raw.decode('utf-8', 'replace').rstrip())[:2000])

    def _dead_reason(self) -> ExternalError:
        code = self.exit_code()
        if code is None:
            return ExternalError(f'外部系统的输出流已关闭：{self.label}')
        return ExternalError(f'外部系统已退出（exit={code}）：{self.label}')

    def _fail_pending(self, error: ExternalError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()


def _kill_tree(pid: int | None, label: str) -> None:
    """杀进程树。Windows 走 `taskkill /T`（只杀这棵树的），POSIX 走 kill。"""
    if pid is None:
        return
    if sys.platform == 'win32':
        subprocess.run(
            ['taskkill', '/PID', str(pid), '/T', '/F'],
            capture_output=True,
            text=True,
            errors='replace',
        )
    else:
        import signal

        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    logger.debug('外部插件 %s 未在 %g s 内自行退出，已按 PID %s 终止进程树', label, SHUTDOWN_GRACE, pid)
