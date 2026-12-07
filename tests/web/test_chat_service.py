"""宿主层：`ChatService` 的工作区口径。

"没绑过工作区"不能是一个分类（别处——沙箱、索引——一律按应用所在目录兜底）：
交给 runner 的工作区必须显式落到应用目录，否则插件作用域与工具落点会是两个地方。
"""

import pytest

from app.common.config import PROJECT_ROOT
from app.web.service.chat_service import ChatService

pytestmark = pytest.mark.anyio


class FakeWorkspaces:
    def __init__(self, bound: str | None) -> None:
        self.bound = bound

    async def for_thread(self, thread_id: str) -> str | None:
        return self.bound


def make_service(workspaces) -> ChatService:
    return ChatService(runner=None, index=None, workspaces=workspaces, protocol=None)


async def test_unbound_thread_falls_back_to_app_dir():
    service = make_service(FakeWorkspaces(None))

    assert await service._scope_workspace('t1') == str(PROJECT_ROOT)


async def test_bound_thread_keeps_its_workspace():
    service = make_service(FakeWorkspaces('C:/some/ws'))

    assert await service._scope_workspace('t1') == 'C:/some/ws'


async def test_stream_and_stuck_reason_use_single_inspect_state():
    """一轮开始与结束的卡点判定走单次 `inspect_state`，不再重复读检查点。"""
    from app.harness.events import InterruptData, MessageEndData, MessageEndEvent

    calls: list[str] = []

    class FakeRunner:
        async def inspect_state(self, thread_id: str, workspace: str | None = None):
            calls.append('inspect_state')
            return ([], True) if len(calls) == 1 else ([], False)

        async def repair_after_abort(self, thread_id: str, workspace: str | None = None) -> int:
            calls.append('repair')
            return 1

        async def stream(self, thread_id: str, message: str, workspace: str | None = None):
            calls.append('stream')
            yield MessageEndEvent(data=MessageEndData(message_id='m1'))

    class FakeIndex:
        async def upsert(self, record):
            calls.append(f'upsert:{record.pending}')

    class FakeProtocol:
        def interrupt_event(self, data: InterruptData):
            return data

        def message_end_event(self, message_id: str):
            return MessageEndEvent(data=MessageEndData(message_id=message_id))

    service = ChatService(
        runner=FakeRunner(),
        index=FakeIndex(),
        workspaces=FakeWorkspaces('C:/some/ws'),
        protocol=FakeProtocol(),
    )
    events = [event async for event in service.stream('t1', 'hello')]
    assert len(events) == 1
    assert calls == ['inspect_state', 'repair', 'stream', 'inspect_state', 'upsert:False']
