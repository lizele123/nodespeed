"""本地 Web 界面：浏览器打开即用。

零依赖：只用标准库 http.server。
后端线程跑测速，进度通过 /api/events 推给前端。
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import __version__
from .runner import RunOptions, run
from .speedtest import Result, sort_results

HERE = Path(__file__).resolve().parent
# 打包成 exe 后 web 资源在 sys._MEIPASS 下
if hasattr(sys, "_MEIPASS"):
    INDEX = Path(sys._MEIPASS) / "web" / "index.html"
else:
    INDEX = HERE / "web" / "index.html"


class State:
    """测速任务状态，线程安全靠 GIL + 简单标志位。"""

    def __init__(self) -> None:
        self.running = False
        self.results: list[Result] = []
        self.total = 0
        self.done = 0
        self.stage = ""
        self.source = ""
        self.core = ""
        self.elapsed = 0.0
        self.error = ""
        self.started = 0.0
        self.q: "queue.Queue[dict]" = queue.Queue()
        self.lock = threading.Lock()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "stage": self.stage,
                "source": self.source,
                "core": self.core,
                "total": self.total,
                "done": self.done,
                "elapsed": round(time.time() - self.started, 1) if self.running else round(self.elapsed, 1),
                "error": self.error,
                "results": [_result_dict(r) for r in self.results],
            }

    def reset(self) -> None:
        with self.lock:
            self.running = True
            self.results = []
            self.total = 0
            self.done = 0
            self.stage = "准备中…"
            self.error = ""
            self.started = time.time()
            self.elapsed = 0.0
            while not self.q.empty():
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    break

    def push(self, kind: str, data: dict | None = None) -> None:
        try:
            self.q.put_nowait({"kind": kind, **(data or {})})
        except queue.Full:
            pass


def _result_dict(r: Result) -> dict:
    return {
        "name": r.name,
        "alive": r.alive,
        "delay_ms": r.delay_ms,
        "jitter_ms": r.jitter_ms,
        "loss": r.loss,
        "speed_mbps": r.speed_mbps,
        "ip": r.ip,
        "region": r.region,
        "status": r.status,
        "error": r.error,
    }


STATE = State()


def _worker(opts: RunOptions) -> None:
    def stage(msg: str) -> None:
        with STATE.lock:
            STATE.stage = msg
        STATE.push("stage", {"stage": msg})

    def progress(r: Result, done: int, total: int) -> None:
        with STATE.lock:
            STATE.results.append(r)
            STATE.done = done
            STATE.total = total
        STATE.push("result", {"result": _result_dict(r), "done": done, "total": total})

    try:
        summary = run(opts, on_progress=progress, on_stage=stage)
        with STATE.lock:
            STATE.results = summary.results
            STATE.source = summary.source
            STATE.core = summary.core_version
            STATE.elapsed = summary.elapsed
            STATE.stage = "完成"
        STATE.push("done", {"elapsed": round(summary.elapsed, 1)})
    except Exception as e:  # noqa: BLE001
        with STATE.lock:
            STATE.error = str(e)
            STATE.stage = "出错"
        STATE.push("error", {"message": str(e)})
    finally:
        with STATE.lock:
            STATE.running = False


class Handler(BaseHTTPRequestHandler):
    server_version = f"nodespeed/{__version__}"

    def log_message(self, *args: object) -> None:  # 静音访问日志
        return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: object, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, b"index.html missing", "text/plain")
            return
        if path == "/api/state":
            self._json(STATE.snapshot())
            return
        if path == "/api/events":
            self._sse()
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/api/start":
            self._send(404, b"not found", "text/plain")
            return

        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            payload = {}

        if STATE.running:
            self._json({"ok": False, "message": "正在测速中"}, 409)
            return

        opts = RunOptions(
            subscription=payload.get("sub") or None,
            workers=int(payload.get("workers") or 32),
            speed=bool(payload.get("speed", True)),
            duration=float(payload.get("duration") or 2.0),
            delay_tries=int(payload.get("tries") or 2),
            delay_timeout=float(payload.get("timeout") or 2.5),
            exit_info=bool(payload.get("exit", True)),
            max_nodes=int(payload.get("max_nodes") or 0),
            only=[s for s in (payload.get("only") or "").split(",") if s.strip()] or None,
        )

        STATE.reset()
        threading.Thread(target=_worker, args=(opts,), daemon=True).start()
        self._json({"ok": True})

    def _sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            while True:
                try:
                    ev = STATE.q.get(timeout=1.0)
                    data = json.dumps(ev, ensure_ascii=False)
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    # 心跳，保持连接
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                if not STATE.running and STATE.q.empty():
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def serve(host: str = "127.0.0.1", port: int = 8787, open_browser: bool = True,
          autostart: bool = False) -> None:
    srv = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}"
    print(f"节点测速已启动：{url}")
    print("浏览器会自动打开，测速会自动开始。")
    print("关掉这个黑色窗口即可停止。\n")

    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    if autostart:
        # 双击 exe 的场景：用户不想再点一次按钮
        threading.Timer(1.2, lambda: _autostart(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


def _autostart(url: str) -> None:
    """页面打开后自动跑一轮，用默认参数（读 Clash Verge 订阅）。"""
    if STATE.running:
        return
    opts = RunOptions(workers=32, duration=2.0, delay_tries=2, delay_timeout=2.5)
    STATE.reset()
    threading.Thread(target=_worker, args=(opts,), daemon=True).start()
