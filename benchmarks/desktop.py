"""Windows 原生桌面持续验证。独立进程运行，隐藏窗口、临时数据库、本地测试模型。"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path


def run(root, seconds):
    os.environ.update(
        SQLITE_PATH=str(root / "desktop.db"),
        PLUGINS_ENABLED="0",
        PLUGIN_WATCH="0",
        AGENT_STUB="0",
        AGENT_GITHUB="0",
        SKILLS_ENABLED="0",
        AGENTS_MD_ENABLED="0",
        LLM_API_KEY="",
        LLM_BASE_URL="http://127.0.0.1:1",
        R_AGENT_DISABLE_PRESETS="",
        R_AGENT_CATALOG_URL="",
        R_AGENT_CATALOG_DIR="",
        PYTHON_DOTENV_DISABLED="1",
        LOG_LEVEL="WARNING",
    )
    import webview

    from app import desktop
    from app.plugins.builtin import model
    from benchmarks.turns import LocalModel

    model.build_model = lambda *args, **kwargs: LocalModel()
    port = desktop._pick_port()
    base = f"http://127.0.0.1:{port}"
    server = desktop._serve_in_background(port)
    results = []
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(suffix, body=None):
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(
            base + "/chat/tasks" + suffix, data, {"Content-Type": "application/json"}
        )
        with client.open(req, timeout=8) as response:
            return json.load(response)["data"]

    def exercise(window):
        try:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if window.evaluate_js(
                    "Boolean(window.taskPanel && window.pywebview?.api?.pick_folder)"
                ):
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("native bridge")
            start = time.monotonic()
            cycles = 0
            while True:
                if not window.evaluate_js("""(() => {
                    document.getElementById('tasksBtn').click();
                    const ready=document.getElementById('tasks').open &&
                        !!document.getElementById('repeatOptions') && !!window.ReadableStream;
                    document.querySelector('[data-view="board"]').click();
                    return ready;
                })()"""):
                    raise RuntimeError("task panel")
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if window.evaluate_js(
                        "document.querySelectorAll('.boardMetrics .metric').length===4"
                    ):
                        break
                    time.sleep(0.15)
                else:
                    raise RuntimeError("engineering board")
                window.evaluate_js("""document.querySelector('[data-view="recipes"]').click()""")
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if window.evaluate_js("""(() => {
                        const editor = document.querySelector('#taskComposer textarea');
                        return !!document.querySelector('#taskComposer button.primary:enabled')
                            && JSON.parse(editor.value).steps[1].approval === true;
                    })()"""):
                        break
                    time.sleep(0.15)
                else:
                    raise RuntimeError("workflow template")
                if not window.evaluate_js("""(() => {
                    const root=document.createElement("section");
                    const get=window.mountSheet(root,{columns:["item","qty"],metric:1,
                      rows:[["<img>",4],["blue",5]],editable:true,summary:"sum"});
                    const box=root.querySelector("input[type=search]");
                    box.value="blue"; box.oninput();
                    const field=root.querySelector("input[type=number]");
                    field.value=7; field.onchange();
                    return !root.querySelector("img") && get().rows[1][1]===7 &&
                        root.querySelector("output").textContent.includes("7");
                })()"""):
                    raise RuntimeError("interactive sheet")
                if cycles == 0:
                    project = window.evaluate_js("window.taskPanel.workspace()")
                    request("/notes", dict(workspace=project, category="约定", body="map-test"))
                    window.evaluate_js("""(() => {
                        document.querySelector('[data-view="lab"]').click();
                        const tabs=[...document.querySelectorAll("#taskComposer button")];
                        tabs.find(b=>b.textContent==="记忆图谱").click();
                    })()""")
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        if window.evaluate_js(
                            'document.querySelector("#taskItems svg")?.textContent.includes("map-test")'
                        ):
                            break
                        time.sleep(0.15)
                    else:
                        raise RuntimeError("memory map")
                    if not window.evaluate_js("""(() => {
                        const tabs=[...document.querySelectorAll("#taskComposer button")];
                        tabs.find(b=>b.textContent==="能力包").click();
                        return !!document.querySelector("#taskComposer input[type=file]");
                    })()"""):
                        raise RuntimeError("pack editor")
                window.evaluate_js("document.getElementById('tasksClose').click()")
                key = request("", dict(workspace=str(root), goal="desktop probe", minutes=1))
                query = urllib.parse.urlencode({"workspace": str(root), "view": "jobs"})
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    jobs = request("?" + query)["jobs"]
                    status = next(job["status"] for job in jobs if job["id"] == key)
                    if status == "done":
                        break
                    if status not in ("queued", "running"):
                        raise RuntimeError("background task")
                    time.sleep(0.25)
                else:
                    raise RuntimeError("queue stalled")
                cycles += 1
                elapsed = time.monotonic() - start
                print("WebView2 cycles", cycles, "seconds", round(elapsed, 2), flush=True)
                if elapsed >= seconds:
                    results.append(cycles)
                    break
                time.sleep(min(15, seconds - elapsed))
        finally:
            window.destroy()

    try:
        desktop._wait_ready(base + "/chat/history?thread_id=__boot__")
        window = webview.create_window(
            "R-agent desktop check",
            base + "/ui/",
            hidden=True,
            focus=False,
            js_api=desktop.DesktopApi(),
            width=desktop.WINDOW_SIZE[0],
            height=desktop.WINDOW_SIZE[1],
        )
        webview.start(
            exercise,
            (window,),
            gui=desktop.GUI_BACKEND,
            private_mode=True,
            storage_path=str(root / "webview"),
        )
        if not results:
            raise RuntimeError("native checks incomplete")
    finally:
        server.should_exit = True
        deadline = time.monotonic() + 12
        while server.started and time.monotonic() < deadline:
            if server.lifespan.shutdown_event.is_set():
                break
            time.sleep(0.1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=0)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "win32" or not 0 <= args.seconds <= 86400:
        parser.error("仅支持 Windows，时长为 0 至 86400 秒")
    if args.child:
        with tempfile.TemporaryDirectory(
            prefix="r-agent-native-", ignore_cleanup_errors=True
        ) as directory:
            run(Path(directory), args.seconds)
    else:
        subprocess.run(
            [sys.executable, "-m", "benchmarks.desktop", "--child", "--seconds", str(args.seconds)],
            timeout=args.seconds + 130,
            check=True,
        )
