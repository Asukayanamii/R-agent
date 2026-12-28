"""内置文件工具的条件写入。撤销仅作用于当前字节仍与本轮输出吻合的文件。"""

import asyncio
import os
from weakref import WeakValueDictionary
import shutil
import tempfile
from pathlib import Path

from langchain_core.tools import ToolException

from app.agent.runtime import current_workspace
from app.agent.sandbox import WRITE, guard_path
from app.agent.turn import current_turn
from app.common.exceptions import InvalidInput

from .common import fail


_writers = WeakValueDictionary()


def workspace_writer(root):
    key = asyncio.get_running_loop(), Path(root)
    return _writers.setdefault(key, asyncio.Lock())


async def write_job(fn, *args, **kwargs):
    """同一工作区串行写，取消请求时先等已启动的磁盘操作结束。"""
    async with workspace_writer(current_workspace.get()):
        job = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            await asyncio.gather(job, return_exceptions=True)
            raise


def _replace(target: Path, expected: bytes | None, content: bytes | None):
    def check():
        if target.is_symlink() or (target.read_bytes() if target.exists() else None) != expected:
            raise OSError(f"{target.name} 已发生变化，未覆盖")

    if content is None:
        check()
        target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if expected is not None:
            shutil.copymode(target, temp)
        check()
        if expected is None:
            os.link(temp, target)
        else:
            os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def commit(files, *, record=True):
    """失败时逆序补偿。仅对工作区内的文件记录撤销数据。"""
    done = []
    try:
        for target, (old, new) in files.items():
            if new == old:
                continue
            _replace(target, old, new)
            done.append((target, old, new))
    except OSError as exc:
        conflicts = []
        for target, old, new in reversed(done):
            try:
                _replace(target, new, old)
            except OSError:
                conflicts.append(str(target))
        if conflicts:
            fail(f"写入失败，以下路径因冲突未能恢复 {conflicts}")
        fail(f"写入失败，已回退本批变更。{exc}")

    turn = current_turn.get()
    if record and turn and os.getenv("AGENT_FILE_HISTORY", "1").strip() != "0":
        for target, old, new in done:
            if not target.is_relative_to(current_workspace.get()):
                continue
            name = target.relative_to(current_workspace.get()).as_posix()
            previous = turn.changes.get(name)
            # 中途用户或其他工具介入过时，只能撤销最后一段连续改动。
            original = previous[0] if previous and previous[1] == old else old
            turn.changes[name] = original, new


def restore(workspace, rows):
    root = Path(workspace).resolve()
    token = current_workspace.set(root)
    try:
        changes = {}
        for name, original, updated, _ in rows:
            target = root / name
            if target.resolve() != target or not target.is_relative_to(root):
                raise InvalidInput("路径已改变，不能撤销")
            guard_path(name, WRITE)
            if not target.is_file() or target.read_bytes() != updated:
                raise InvalidInput(f"{name} 在本轮后已被修改，保留现状")
            changes[target] = updated, original
        commit(changes, record=False)
    except (OSError, ValueError, ToolException) as exc:
        raise InvalidInput(str(exc)) from exc
    finally:
        current_workspace.reset(token)
