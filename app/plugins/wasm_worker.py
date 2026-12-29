"""独立解释器的单次计算入口。只从标准输入读取二进制模块和 UTF-8 参数。"""

import sys


def execute(binary, payload):
    import wasmtime as wasm

    config = wasm.Config()
    config.consume_fuel = True
    config.wasm_threads = False
    config.wasm_memory64 = False
    config.wasm_multi_memory = False
    config.parallel_compilation = False
    engine = wasm.Engine(config)
    module = wasm.Module(engine, binary)
    if module.imports:
        raise ValueError("host imports disabled")
    store = wasm.Store(engine)
    store.set_limits(
        memory_size=2 * 1024 * 1024, table_elements=1024, instances=1, tables=1, memories=1
    )
    store.set_fuel(2_000_000)
    exports = wasm.Instance(store, module, []).exports(store)
    memory = exports["memory"]
    run = exports["run"]
    if not isinstance(memory, wasm.Memory) or not isinstance(run, wasm.Func):
        raise ValueError("invalid exports")
    signature = run.type(store)
    if signature.params != [wasm.ValType.i32()] or signature.results != [wasm.ValType.i32()]:
        raise ValueError("invalid signature")
    memory.write(store, payload)
    length = run(store, len(payload))
    if not 0 <= length <= min(16384, memory.data_len(store)):
        raise ValueError("invalid length")
    result = bytes(memory.read(store, 0, length))
    result.decode("utf-8")
    return result


if __name__ == "__main__":
    try:
        stream = sys.stdin.buffer
        size = int.from_bytes(stream.read(4), "big")
        if not 8 <= size <= 262144:
            raise ValueError()
        code = stream.read(size)
        text = stream.read(16385)
        if not code.startswith(b"\x00asm") or len(code) != size or len(text) > 16384:
            raise ValueError()
        sys.stdout.buffer.write(execute(code, text))
    except Exception:
        raise SystemExit(1)
