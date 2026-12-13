"""命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata

from . import __version__
from .runner import RunOptions, run
from .speedtest import Result, sort_results

_ANSI = {
    "reset": "\033[0m",
    "dim": "\033[2m",
    "bold": "\033[1m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
}


def _use_color() -> bool:
    if not sys.stdout.isatty():
        return False
    if sys.platform.startswith("win"):
        try:
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
            return True
        except Exception:  # noqa: BLE001
            return False
    return True


_COLOR = _use_color()


def c(text: str, style: str) -> str:
    return f"{_ANSI[style]}{text}{_ANSI['reset']}" if _COLOR else text


def display_width(s: str) -> int:
    """终端显示宽度：东亚宽字符算 2，零宽字符算 0。"""
    w = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        eaw = unicodedata.east_asian_width(ch)
        w += 2 if eaw in ("W", "F") else 1
    return w


def pad(s: str, width: int) -> str:
    return s + " " * max(0, width - display_width(s))


def truncate(s: str, width: int) -> str:
    if display_width(s) <= width:
        return s
    out, w = "", 0
    for ch in s:
        cw = display_width(ch)
        if w + cw > width - 1:
            break
        out += ch
        w += cw
    return out + "…"


def render_table(results: list[Result], show_speed: bool = True) -> str:
    if not results:
        return "（没有结果）"

    headers = ["#", "节点", "延迟", "抖动", "丢包"]
    if show_speed:
        headers.append("速度")
    headers += ["出口 IP", "地区", "状态", "备注"]

    rows = []
    for i, r in enumerate(results, 1):
        row = [
            str(i),
            truncate(r.name, 38),
            f"{r.delay_ms:.0f} ms" if r.delay_ms is not None else "—",
            f"{r.jitter_ms:.0f} ms" if r.jitter_ms is not None else "—",
            f"{r.loss * 100:.0f}%" if r.alive else "—",
        ]
        if show_speed:
            row.append(f"{r.speed_mbps:.1f} Mbps" if r.speed_mbps is not None else "—")
        row += [r.ip or "—", r.region or "—", r.status, truncate(r.error, 30) if r.error else "—"]
        rows.append(row)

    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))

    lines = []
    head = "  ".join(pad(h, widths[i]) for i, h in enumerate(headers))
    lines.append(c(head, "bold"))
    lines.append(c("─" * (sum(widths) + 2 * (len(widths) - 1)), "dim"))

    for row in rows:
        lines.append("  ".join(pad(cell, widths[i]) for i, cell in enumerate(row)))

    # 给整行上色：不可用置灰，速度按档位着色
    colored = lines[:2]
    for idx, row in enumerate(rows):
        r = results[idx]
        cells = [pad(cell, widths[i]) for i, cell in enumerate(row)]
        line = "  ".join(cells)
        if not r.alive:
            line = c(line, "dim")
        elif r.speed_mbps is not None:
            if r.speed_mbps >= 50:
                line = c(line, "green")
            elif r.speed_mbps >= 10:
                line = c(line, "yellow")
        colored.append(line)
    return "\n".join(colored)


def render_summary(results: list[Result], elapsed: float) -> str:
    alive = [r for r in results if r.alive]
    if not alive:
        return c(f"全部 {len(results)} 个节点不可用，耗时 {elapsed:.1f}s", "red")

    fastest = max((r for r in alive if r.speed_mbps is not None),
                  key=lambda r: r.speed_mbps or 0, default=None)
    lowest = min((r for r in alive if r.delay_ms is not None),
                 key=lambda r: r.delay_ms or 0, default=None)

    parts = [
        f"可用 {c(str(len(alive)), 'green')}/{len(results)}",
        f"耗时 {c(f'{elapsed:.1f}s', 'cyan')}",
    ]
    if fastest and fastest.speed_mbps:
        parts.append(f"最快 {c(fastest.name, 'bold')} {fastest.speed_mbps:.1f} Mbps")
    if lowest and lowest.delay_ms:
        parts.append(f"最低延迟 {c(lowest.name, 'bold')} {lowest.delay_ms:.0f} ms")
    return "  |  ".join(parts)


def to_json(results: list[Result], elapsed: float, source: str) -> str:
    return json.dumps(
        {
            "source": source,
            "elapsed_sec": round(elapsed, 2),
            "nodes": [
                {
                    "name": r.name,
                    "alive": r.alive,
                    "delay_ms": r.delay_ms,
                    "jitter_ms": r.jitter_ms,
                    "loss": r.loss,
                    "speed_mbps": r.speed_mbps,
                    "ip": r.ip,
                    "region": r.region,
                    "error": r.error,
                }
                for r in results
            ],
        },
        ensure_ascii=False,
        indent=2,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodespeed",
        description="VPN / 代理节点测速：并发测延迟与下载速度",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  nodespeed                      自动读取 Clash Verge 订阅并测速\n"
            "  nodespeed --no-speed           只测延迟（最快，几秒出结果）\n"
            "  nodespeed --sub my.yaml        指定订阅文件\n"
            "  nodespeed --sub https://...    拉订阅链接\n"
            "  nodespeed --duration 2         缩短下载采样时间\n"
            "  nodespeed --json > out.json    导出 JSON\n"
        ),
    )
    p.add_argument("--sub", default=None, help="订阅来源：文件路径 / URL / '-' 标准输入；缺省读 Clash Verge")
    p.add_argument("--gui", action="store_true", help="启动浏览器图形界面")
    p.add_argument("--port", type=int, default=8787, help="GUI 端口（默认 8787）")
    p.add_argument("--no-open", action="store_true", help="GUI 不自动打开浏览器")
    p.add_argument("-w", "--workers", type=int, default=32, help="并发数（默认 32）")
    p.add_argument("--no-speed", action="store_true", help="只测延迟，跳过下载")
    p.add_argument("--duration", type=float, default=3.0, help="下载采样秒数（默认 3）")
    p.add_argument("--tries", type=int, default=2, help="延迟采样次数（默认 2）")
    p.add_argument("--timeout", type=float, default=2.5, help="单次握手超时秒（默认 2.5）")
    p.add_argument("--no-exit", action="store_true", help="不查出口 IP（更快）")
    p.add_argument("--max-nodes", type=int, default=0, help="最多测多少个节点（0 不限）")
    p.add_argument("--only", default=None, help="只测这些节点，逗号分隔")
    p.add_argument("--sort", choices=["speed", "delay", "name"], default="speed", help="排序方式")
    p.add_argument("--core", default=None, help="指定 mihomo 内核路径")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--keep-temp", action="store_true", help="保留临时目录（排错用）")
    p.add_argument("--version", action="version", version=f"nodespeed {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.gui:
        from .server import serve

        serve(port=args.port, open_browser=not args.no_open)
        return 0

    opts = RunOptions(
        subscription=args.sub,
        workers=args.workers,
        speed=not args.no_speed,
        duration=args.duration,
        delay_tries=args.tries,
        delay_timeout=args.timeout,
        exit_info=not args.no_exit,
        max_nodes=args.max_nodes,
        only=[s.strip() for s in args.only.split(",") if s.strip()] if args.only else None,
        core_bin=args.core,
        keep_temp=args.keep_temp,
    )

    quiet = args.json

    def stage(msg: str) -> None:
        if not quiet:
            print(c(f"▸ {msg}", "dim"), flush=True)

    def progress(r: Result, done: int, total: int) -> None:
        if quiet:
            return
        mark = c("✓", "green") if r.alive else c("✗", "red")
        extra = ""
        if r.alive:
            extra = f"{r.delay_ms:.0f}ms"
            if r.speed_mbps is not None:
                extra += f" {r.speed_mbps:.1f}Mbps"
        print(f"  [{done}/{total}] {mark} {truncate(r.name, 34):<34} {extra}", flush=True)

    try:
        summary = run(opts, on_progress=progress, on_stage=stage)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001
        print(c(f"错误: {e}", "red"), file=sys.stderr)
        return 1

    results = sort_results(summary.results, args.sort)

    if args.json:
        print(to_json(results, summary.elapsed, summary.source))
        return 0

    print()
    print(f"订阅: {summary.source}  |  内核: mihomo {summary.core_version}")
    print(render_table(results, show_speed=opts.speed))
    print()
    print(render_summary(results, summary.elapsed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
