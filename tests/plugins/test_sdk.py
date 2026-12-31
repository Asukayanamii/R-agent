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


def test_dev_projects(tmp_path, capsys):
    a, b = tmp_path / "alpha", tmp_path / "beta"
    for folder in (a, b):
        sdk.main(["init", str(folder)])
        with pytest.raises(FileExistsError):
            sdk.initialize(folder)

    def dependency(folder, requires):
        spec = sdk.Project.read(folder)
        spec.requires = requires
        (folder / "project.json").write_text(spec.model_dump_json())

    dependency(a, {"beta": "0.1.0"})
    with pytest.raises(ValueError):
        sdk.inspect_projects([a])
    report = sdk.inspect_projects([a, b], True)
    assert list(report) == ["beta", "alpha"] and "hello" not in str(report)
    sdk.main(["release", str(tmp_path / "release.json"), str(a), str(b)])
    assert len(sdk.manifest((tmp_path / "release.json").read_bytes())) == 2
    dependency(b, {"alpha": "0.1.0"})
    with pytest.raises(ValueError):
        sdk.inspect_projects([a, b])
    dependency(b, {})
    dependency(a, {"beta": "1.0.0"})
    with pytest.raises(ValueError):
        sdk.inspect_projects([a, b])
    (b / "project.json").write_text(
        sdk.Project.read(b).model_dump_json().replace("hello", "changed")
    )
    with pytest.raises(ValueError):
        sdk.inspect_projects([b], True)
