"""定位并管理 mihomo 内核进程。

设计要点：
- 不与用户正在运行的 Clash Verge 冲突：独立工作目录、独立端口、独立进程。
- 订阅文件原样交给 mihomo 解析，本模块不解析 YAML，因此零第三方依赖，
  且 mihomo 支持的所有协议/格式都能直接吃。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# 内核候选路径（Windows / macOS / Linux 常见安装位置）
_CANDIDATES = [
    # Clash Verge (Windows)
    r"C:\Program Files\Clash Verge\verge-mihomo.exe",
    r"C:\Program Files\Clash Verge\verge-mihomo-alpha.exe",
    # 项目内置
    "bin/mihomo.exe",
    "bin/mihomo",
    # PATH
    "mihomo",
    "mihomo.exe",
    "clash-meta",
    "clash",
]


def _is_windows() -> bool:
    return sys.platform.startswith("win")


def find_core(explicit: str | None = None) -> str:
    """定位 mihomo/clash-meta 内核可执行文件。

    顺序：显式指定 > 环境变量 MIHOMO_BIN > 项目 bin/ > 常见安装路径 > PATH。
    找不到时抛 FileNotFoundError，并给出可操作的提示。
    """
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        raise FileNotFoundError(f"指定的内核不存在: {explicit}")

    env = os.environ.get("MIHOMO_BIN")
    if env and Path(env).is_file():
        return env

    here = Path(__file__).resolve().parent.parent
    for rel in ("bin/mihomo.exe", "bin/mihomo"):
        p = here / rel
        if p.is_file():
            return str(p)

    for c in _CANDIDATES:
        if os.path.isabs(c):
            if Path(c).is_file():
                return c
        else:
            found = shutil.which(c)
            if found:
                return found

    # 兜底：扫描 Clash Verge 目录（版本更新后文件名可能变化）
    for base in (r"C:\Program Files", r"C:\Program Files (x86)"):
        d = Path(base)
        if not d.is_dir():
            continue
        for sub in d.glob("*Clash*"):
            for exe in sub.glob("*mihomo*.exe"):
                return str(exe)

    raise FileNotFoundError(
        "找不到 mihomo 内核。请任选其一：\n"
        "  1) 用 --core 指定可执行文件路径\n"
        "  2) 设置环境变量 MIHOMO_BIN\n"
        "  3) 把内核放到项目 bin/ 目录（见 README）\n"
        "  4) 安装 Clash Verge（内核会随之附带）"
    )


def free_port(start: int = 19000, end: int = 19999) -> int:
    """在区间内找一个空闲端口。"""
    for port in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"{start}-{end} 区间内没有空闲端口")


def _api_get(api: str, path: str, timeout: float = 3.0) -> Any:
    url = f"http://{api}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as f:
        return json.loads(f.read().decode("utf-8", "replace"))


class Core:
    """一个独立的 mihomo 实例。

    用法：
        with Core(config_path) as core:
            names = core.proxy_names()
    """

    def __init__(
        self,
        config_path: str | Path,
        workdir: str | Path,
        core_bin: str | None = None,
        api_port: int | None = None,
    ) -> None:
        self.config_path = Path(config_path).resolve()
        self.workdir = Path(workdir).resolve()
        self.core_bin = find_core(core_bin)
        self.api_port = api_port or free_port()
        self.api = f"127.0.0.1:{self.api_port}"
        self._proc: subprocess.Popen | None = None
        self._log = None

    # ---------- 生命周期 ----------

    def start(self, timeout: float = 15.0) -> "Core":
        self.workdir.mkdir(parents=True, exist_ok=True)
        log_path = self.workdir / "mihomo.log"
        self._log = open(log_path, "w", encoding="utf-8", errors="replace")

        cmd = [self.core_bin, "-d", str(self.workdir), "-f", str(self.config_path)]
        flags = 0
        if _is_windows():
            # 避免弹出黑框
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = subprocess.Popen(
            cmd,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            cwd=str(self.workdir),
            creationflags=flags,
        )

        deadline = time.time() + timeout
        last_err: Exception | None = None
        while time.time() < deadline:
            if self._proc.poll() is not None:
                tail = ""
                try:
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-800:]
                except OSError:
                    pass
                raise RuntimeError(
                    f"内核启动后立刻退出（exit={self._proc.returncode}）：\n{tail}"
                )
            try:
                _api_get(self.api, "/version", timeout=1.0)
                return self
            except Exception as e:  # noqa: BLE001 - 启动期任何异常都重试
                last_err = e
                time.sleep(0.25)
        self.stop()
        raise RuntimeError(f"内核 API 在 {timeout}s 内未就绪: {last_err}")

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        self._proc = None
        if self._log:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None

    def __enter__(self) -> "Core":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # ---------- 查询 ----------

    def version(self) -> str:
        try:
            return _api_get(self.api, "/version").get("version", "?")
        except Exception:  # noqa: BLE001
            return "?"

    def proxies(self) -> dict[str, Any]:
        return _api_get(self.api, "/proxies").get("proxies", {})

    def proxy_names(self) -> list[str]:
        """真实出口节点名（排除内置策略类型）。"""
        builtin = {
            "Compatible", "Direct", "Reject", "RejectDrop", "Pass", "PassRule",
            "Selector", "URLTest", "Fallback", "LoadBalance", "Relay", "Unknown",
        }
        out = []
        for name, info in self.proxies().items():
            if info.get("type") in builtin:
                continue
            if info.get("hidden"):
                continue
            out.append(name)
        return out

    def node_info(self, name: str) -> dict[str, Any]:
        try:
            return _api_get(self.api, f"/proxies/{_quote(name)}")
        except Exception:  # noqa: BLE001
            return {}


def _quote(s: str) -> str:
    from urllib.parse import quote

    return quote(s, safe="")
