"""nodespeed 桌面版入口：双击即用。

双击 exe → 自动开浏览器 → 自动开始测速。
没有登录态、没有配置、没有参数要填。
"""

from __future__ import annotations

import os
import sys


def _fatal(msg: str) -> None:
    print(f"\n{msg}\n", file=sys.stderr)
    if sys.platform.startswith("win"):
        try:
            input("按回车键关闭…")
        except (EOFError, KeyboardInterrupt):
            pass
    raise SystemExit(1)


def main() -> int:
    # 打包成单文件后，资源在 sys._MEIPASS 里
    if hasattr(sys, "_MEIPASS"):
        os.environ.setdefault("NODESPEED_WEB", os.path.join(sys._MEIPASS, "web"))

    try:
        from nodespeed.core import find_core
    except Exception as e:  # noqa: BLE001
        _fatal(f"程序文件损坏：{e}")
        return 1

    # 内核检查：找不到就把原因说清楚，而不是启动后一脸懵
    try:
        find_core()
    except FileNotFoundError as e:
        _fatal(
            "找不到 mihomo 内核（测速引擎）。\n\n"
            "解决办法（任选其一）：\n"
            "  1. 装 Clash Verge —— 最省事，内核会自动带上\n"
            "  2. 下载内核放到程序同目录的 bin\\ 文件夹\n"
            "     https://github.com/MetaCubeX/mihomo/releases\n"
            "  3. 把 mihomo.exe 路径设到环境变量 MIHOMO_BIN\n\n"
            f"详情：{e}"
        )
        return 1

    from nodespeed.server import serve

    port = int(os.environ.get("NODESPEED_PORT") or 8787)
    # 端口被占就顺延
    import socket

    for _ in range(20):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                break
            except OSError:
                port += 1
    else:
        _fatal("找不到可用端口（8787-8806 都被占用了）")
        return 1

    serve(port=port, open_browser=True, autostart=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
