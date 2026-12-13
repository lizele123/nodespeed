"""订阅来源：本地文件 / URL / Clash Verge 本地配置。"""

from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path


def verge_profiles_dir() -> Path | None:
    """定位 Clash Verge 的 profiles 目录（含订阅 yaml）。"""
    home = Path.home()
    cands = []
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        if appdata:
            cands.append(Path(appdata) / "io.github.clash-verge-rev.clash-verge-rev" / "profiles")
    elif sys.platform == "darwin":
        cands.append(home / "Library" / "Application Support" / "io.github.clash-verge-rev.clash-verge-rev" / "profiles")
    else:
        cands.append(home / ".config" / "io.github.clash-verge-rev.clash-verge-rev" / "profiles")

    for c in cands:
        if c.is_dir():
            return c
    return None


def list_verge_profiles() -> list[Path]:
    """列出本地订阅文件（排除模板类小文件）。"""
    d = verge_profiles_dir()
    if not d:
        return []
    out = []
    for p in sorted(d.glob("*.yaml")):
        try:
            if p.stat().st_size < 512:  # 模板文件都很小
                continue
        except OSError:
            continue
        out.append(p)
    return out


def pick_largest_profile() -> Path | None:
    """挑节点最多的订阅（通常体积最大）。"""
    files = list_verge_profiles()
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


def load_from_file(path: str | Path) -> str:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"订阅文件不存在: {p}")
    return p.read_text(encoding="utf-8", errors="replace")


def load_from_url(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Clash-Verge/v1.19.33 nodespeed/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as f:
        raw = f.read()
    return raw.decode("utf-8", errors="replace")


def load_subscription(source: str | None) -> tuple[str, str]:
    """按来源加载订阅，返回 (文本, 来源描述)。

    source 语义：
        None / "auto" / "verge"  -> 自动挑 Clash Verge 里最大的订阅
        "http(s)://..."          -> 拉取 URL
        其他                     -> 当作本地文件路径
    """
    if source in (None, "", "auto", "verge"):
        p = pick_largest_profile()
        if p is None:
            raise FileNotFoundError(
                "没找到 Clash Verge 的订阅目录。\n"
                "请用 --sub 指定订阅文件路径，或 --sub <订阅URL>，"
                "或 --sub - 从标准输入读取。"
            )
        return load_from_file(p), f"Clash Verge 本地订阅 {p.name}"

    if source == "-":
        return sys.stdin.read(), "标准输入"

    if source.startswith(("http://", "https://")):
        return load_from_url(source), "订阅 URL"

    return load_from_file(source), f"文件 {Path(source).name}"
