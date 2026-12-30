import hashlib
import json

import pytest

from app.plugins import sdk


def test_pack_and_diff(tmp_path, capsys):
    def write(name, value):
        path = tmp_path / (name + ".json")
        path.write_text(
            json.dumps(
                dict(
                    api="lookup:v1",
                    name=name,
                    version="1.0.0",
                    title="Example",
                    permission="read:entries",
                    entries={"key": value},
                )
            )
        )
        return path

    a, b, c = write("alpha", "private"), write("beta", "old"), write("gamma", "new")
    one, two = tmp_path / "one", tmp_path / "two"
    digest = sdk.pack(one, [b, a])
    assert digest == hashlib.sha256(one.read_bytes()).hexdigest()
    assert [item.name for item in sdk.manifest(one.read_bytes())] == ["alpha", "beta"]
    with pytest.raises(FileExistsError):
        sdk.pack(one, [c])
    with pytest.raises(ValueError):
        sdk.pack(two, [a, a])
    assert not two.exists()
    write("alpha", "private-updated")
    sdk.main(["pack", str(two), str(a), str(c)])
    sdk.main(["check", str(two)])
    sdk.main(["diff", str(one), str(two)])
    output = capsys.readouterr().out
    assert "private" not in output
    changes = json.loads(output.splitlines()[-1])
    assert list(changes["changed"]) == ["alpha"]
    assert list(changes["removed"]) == ["beta"]
    assert list(changes["added"]) == ["gamma"]
    for data in (b"[]", b'[{"name":"one","name":"two"}]', b" " * (sdk.LIMIT + 1)):
        with pytest.raises(ValueError):
            sdk.manifest(data)
