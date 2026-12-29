import pytest

from benchmarks.soak import cycle


@pytest.mark.anyio
async def test_repeated_faults(tmp_path):
    for n in range(3):
        await cycle(tmp_path / "test.db", n)
