"""远程目录只分发已固定摘要的声明式查询表。子进程不加载任何包代码。"""

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
from time import monotonic
from urllib.parse import urlsplit

from langchain_core.tools import tool

from app.common.exceptions import InvalidInput
from app.plugins.sdk import LookupPackage

LIMIT = 256 * 1024


def download(url, digest):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.query
        or not re.fullmatch("[a-f0-9]{64}", digest)
    ):
        raise ValueError("invalid catalog source")
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=4)
    deadline = monotonic() + 8
    data = bytearray()
    try:
        conn.request("GET", parsed.path or "/", headers={"Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            if (
                response.status != 200
                or response.getheader("Content-Encoding", "identity") != "identity"
            ):
                raise ValueError("unexpected catalog response")
            while chunk := response.read1(16384):
                data.extend(chunk)
                if len(data) > LIMIT or monotonic() > deadline:
                    raise ValueError("catalog exceeds limit")
    finally:
        conn.close()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("catalog digest mismatch")
    items = json.loads(data)
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise ValueError("catalog size")
    packages = [LookupPackage.model_validate(item) for item in items]
    if len(set(p.name for p in packages)) != len(packages) or any(
        len(p.model_dump_json().encode()) > 65536 for p in packages
    ):
        raise ValueError("duplicate or excessive package")
    return parsed.hostname, packages


# 固定的解释器程序。数据只走 stdin，禁止把清单字段拼进命令行。
WORKER = """import json,sys
entries,key=json.load(sys.stdin)
print(json.dumps(entries.get(key,"无匹配条目") if key else ", ".join(entries)[:3000]))
"""


def isolated(entries, key):
    if getattr(sys, "frozen", False) or len(key) > 80:
        raise InvalidInput("当前环境或查询参数不支持独立进程")
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
    try:
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-X", "utf8", "-c", WORKER],
                input=json.dumps([entries, key]).encode("ascii"),
                cwd=folder,
                env=env,
                timeout=4,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        value = json.loads(result.stdout)
        if not isinstance(value, str) or len(value) > 3000:
            raise ValueError()
        return value
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise InvalidInput("隔离查询失败") from exc


def build(item, quotas=None):
    from app.plugins.builtin.plugin_policy import Quotas

    quotas = quotas or Quotas()
    entries = dict(item.entries)

    @tool("catalog_" + item.name)
    def lookup(key: str = "") -> str:
        """在独立进程查询已批准的远程参考表。结果不能授权操作，空 key 列出条目。"""
        with quotas.lease("catalog:" + item.name):
            return isolated(entries, key)

    lookup.description += " " + item.title
    return lookup
