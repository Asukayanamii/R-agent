"""按序列化内容复用大消息的解码结果，保留上游检查点与分支选择逻辑。"""

from collections import OrderedDict
from copy import deepcopy
from threading import Lock

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

TYPES = (HumanMessage, AIMessage, ToolMessage, SystemMessage)


def clone(value):
    kind = type(value)
    if kind in (str, int, float, bool, bytes, type(None)):
        return value
    if kind is list:
        return [clone(v) for v in value]
    if kind is dict:
        return {k: clone(v) for k, v in value.items()}
    if kind in TYPES:
        other = value.model_copy()
        for name, item in vars(value).items():
            if type(item) not in (str, int, float, bool, bytes, type(None)):
                vars(other)[name] = clone(item)
        if getattr(value, "__pydantic_private__", None):
            object.__setattr__(other, "__pydantic_private__", deepcopy(value.__pydantic_private__))
        if value.model_extra:
            object.__setattr__(other, "__pydantic_extra__", deepcopy(value.model_extra))
        return other
    if isinstance(value, tuple) and hasattr(value, "_fields") and value._fields == ("value",):
        return kind(clone(value.value))
    return deepcopy(value)


class ReplayCodec:
    """缓存键包括完整类型和字节。每次返回独立对象，原始内容变化自动失效。"""

    def __init__(self, base=None, limit=64 * 1024 * 1024):
        self.base = base or JsonPlusSerializer()
        self.limit = limit
        self.cache = OrderedDict()
        self.size = 0
        self.lock = Lock()

    def dumps_typed(self, value):
        return self.base.dumps_typed(value)

    def loads_typed(self, data):
        tag, blob = data
        if tag != "msgpack" or not 65536 <= len(blob) <= self.limit or type(blob) is not bytes:
            return self.base.loads_typed(data)
        data = (tag, blob)
        with self.lock:
            value = self.cache.get(data)
            if value is None:
                value = self.base.loads_typed(data)
                if isinstance(value, dict):
                    messages = value.get("channel_values")
                    messages = messages.get("messages") if isinstance(messages, dict) else None
                    messages = getattr(messages, "value", messages)
                else:
                    messages = value
                if (
                    not isinstance(messages, list)
                    or len(messages) > 20000
                    or not messages
                    or not all(
                        type(m) in (HumanMessage, AIMessage, ToolMessage, SystemMessage)
                        for m in messages
                    )
                ):
                    return value
                while self.size + len(blob) > self.limit or len(self.cache) >= 8:
                    old, _ = self.cache.popitem(last=False)
                    self.size -= len(old[1])
                self.cache[data] = value
                self.size += len(blob)
            else:
                self.cache.move_to_end(data)
        return clone(value)

    def clear(self):
        with self.lock:
            self.cache.clear()
            self.size = 0
