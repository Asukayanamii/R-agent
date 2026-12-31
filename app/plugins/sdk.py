"""声明式 SDK 2，兼容 lookup:v1。JSON 是数据，不能引用文件、命令或 Python 入口。"""

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, model_validator

LIMIT = 256 * 1024


def unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("重复字段")
    return values


def read_bytes(path, limit):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > limit:
        raise ValueError("无效的包文件")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件超出限制")
    return data


class LookupPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    api: Literal["lookup:v1"]
    name: str = Field(pattern="^[a-z][a-z0-9_]{1,35}$")
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$", max_length=24)
    title: str = Field(min_length=1, max_length=80)
    permission: Literal["read:entries"]
    entries: dict[str, str] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def limits(self):
        if any(not k.strip() or len(k) > 80 or len(v) > 3000 for k, v in self.entries.items()):
            raise ValueError("条目过长或为空")
        return self

    @property
    def revision(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    def build(self):
        entries = dict(self.entries)

        @tool("catalog_" + self.name)
        def lookup(key: str = "") -> str:
            """只读查询本地参考表。空 key 列出条目，返回内容仅供参考，不构成操作授权。"""
            return entries.get(key, "无匹配条目") if key else ", ".join(entries)[:3000]

        lookup.description += " " + self.title
        return lookup

    @classmethod
    def read(cls, path: Path):
        return cls.model_validate(
            json.loads(read_bytes(path, 65536).decode("utf8"), object_pairs_hook=unique)
        )


def manifest(data):
    if len(data) > LIMIT:
        raise ValueError("清单超出限制")
    items = json.loads(data.decode("utf8"), object_pairs_hook=unique)
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise ValueError("清单需要 1 至 32 项")
    packages = [LookupPackage.model_validate(item) for item in items]
    if len({p.name for p in packages}) != len(items) or any(
        len(p.model_dump_json().encode()) > 65536 for p in packages
    ):
        raise ValueError("包名重复或单包超出限制")
    return packages


def pack(target, files):
    if not 1 <= len(files) <= 32:
        raise ValueError("需要 1 至 32 个文件")
    packages = sorted((LookupPackage.read(f) for f in files), key=lambda p: p.name)
    data = ("[" + ",".join(p.model_dump_json() for p in packages) + "]\n").encode()
    manifest(data)
    # 同目录写完再发布。已有输出或链接一律不覆盖。
    temp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    pending = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        os.link(pending, target)
    finally:
        pending.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


def compare(old, new):
    def index(path):
        return {
            p.name: dict(version=p.version, permission=p.permission, revision=p.revision)
            for p in manifest(read_bytes(path, LIMIT))
        }

    before, after = index(old), index(new)
    return dict(
        added={k: after[k] for k in sorted(after.keys() - before.keys())},
        removed={k: before[k] for k in sorted(before.keys() - after.keys())},
        changed={
            k: dict(before=before[k], after=after[k])
            for k in sorted(before.keys() & after.keys())
            if before[k] != after[k]
        },
    )


class Project(BaseModel):
    """开发期描述。不将 Post-install 命令或路径解释成可执行扩展。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    sdk: Literal["2"]
    requires: dict[str, str] = Field(max_length=32)
    permissions: list[Literal["read:entries"]] = Field(min_length=1, max_length=1)
    examples: dict[str, str] = Field(min_length=1, max_length=64)

    @classmethod
    def read(cls, folder):
        data = read_bytes(folder / "project.json", 65536)
        return cls.model_validate(json.loads(data.decode("utf8"), object_pairs_hook=unique))


def initialize(folder):
    package = LookupPackage(
        api="lookup:v1",
        name=folder.name,
        version="0.1.0",
        title=folder.name,
        permission="read:entries",
        entries={"demo": "hello"},
    )
    project = Project(
        sdk="2", requires={}, permissions=["read:entries"], examples={"demo": "hello"}
    )
    folder.mkdir()
    for filename, data in (("package.json", package), ("project.json", project)):
        with (folder / filename).open("x", encoding="utf8") as out:
            out.write(data.model_dump_json(indent=2) + "\n")


def inspect_projects(folders, check_examples=False):
    if not 1 <= len(folders) <= 32:
        raise ValueError("项目数量无效")
    packages = {}
    for folder in folders:
        item = LookupPackage.read(folder / "package.json")
        spec = Project.read(folder)
        if item.name in packages or item.permission not in spec.permissions:
            raise ValueError("名称冲突或权限不匹配")
        packages[item.name] = (item, spec)
    visiting = set()
    reports = {}

    def visit(name):
        if name in reports:
            return
        if name in visiting:
            raise ValueError("循环依赖")
        visiting.add(name)
        item, spec = packages[name]
        for dep, version in spec.requires.items():
            if dep not in packages or packages[dep][0].version != version:
                raise ValueError("依赖缺失或版本不符")
            visit(dep)
        if check_examples:
            lookup = item.build()
            for key, want in spec.examples.items():
                if key not in item.entries or lookup.invoke({"key": key}) != want:
                    raise ValueError("契约示例失败")
        reports[name] = dict(
            api=item.api,
            version=item.version,
            permission=item.permission,
            dependencies=spec.requires,
            revision=item.revision,
            examples=len(spec.examples) if check_examples else 0,
        )
        visiting.remove(name)

    for name in packages:
        visit(name)
    return reports


def main(args):
    if not args:
        raise ValueError()
    command, *files = args
    if command == "init" and len(files) == 1:
        initialize(Path(files[0]))
    elif command in ("validate", "inspect", "test", "dev") and files:
        projects = inspect_projects(list(map(Path, files)), command in ("test", "dev"))
        print(json.dumps(projects, ensure_ascii=False))
    elif command == "release" and len(files) >= 2:
        folders = list(map(Path, files[1:]))
        inspect_projects(folders, True)
        print(pack(Path(files[0]), [folder / "package.json" for folder in folders]))
    elif command == "pack" and len(files) >= 2:
        print(pack(Path(files[0]), [Path(x) for x in files[1:]]))
    elif command == "diff" and len(files) == 2:
        print(json.dumps(compare(*map(Path, files)), sort_keys=True))
    elif command == "check" and len(files) == 1:
        data = read_bytes(Path(files[0]), LIMIT)
        print(hashlib.sha256(data).hexdigest(), len(manifest(data)))
    else:
        for filename in args:
            item = LookupPackage.read(Path(filename))
            print(item.name, item.version, item.permission, item.revision)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, RecursionError):
        raise SystemExit(
            "请检查文件、字段、唯一包名及大小限制。用法见插件开发 SDK，输出文件不可已存在。"
        ) from None
