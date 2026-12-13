"""运行器：把「生成配置 → 启动内核 → 并发测速 → 收尾」串成一条线。"""

from __future__ import annotations

import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config as cfgmod
from . import speedtest
from .core import Core, free_port
from .subscribe import load_subscription


@dataclass
class RunOptions:
    subscription: str | None = None
    workers: int = 32
    speed: bool = True
    duration: float = 3.0
    delay_tries: int = 2
    delay_timeout: float = 2.5
    exit_info: bool = True
    max_nodes: int = 0
    only: list[str] | None = None
    core_bin: str | None = None
    keep_temp: bool = False


@dataclass
class RunSummary:
    results: list[speedtest.Result]
    source: str
    core_version: str
    elapsed: float
    total_nodes: int


def run(
    opts: RunOptions,
    on_progress: Callable[[speedtest.Result, int, int], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
) -> RunSummary:
    def stage(msg: str) -> None:
        if on_stage:
            on_stage(msg)

    t_start = time.perf_counter()

    stage("加载订阅…")
    text, source_desc = load_subscription(opts.subscription)

    tmp = Path(tempfile.mkdtemp(prefix="nodespeed-"))
    try:
        api_port = free_port(19000, 19999)
        base_port = free_port(20000, 29000)

        stage("生成配置…")
        cfg, nodes = cfgmod.build_config(
            text,
            api_port=api_port,
            base_port=base_port,
            node_names=opts.only,
            max_nodes=opts.max_nodes,
        )
        cfg_path = cfgmod.write_config(cfg, tmp / "config.yaml")

        stage("启动内核…")
        core = Core(cfg_path, workdir=tmp / "work", core_bin=opts.core_bin, api_port=api_port)
        try:
            core.start()
            ver = core.version()

            # 以 mihomo 实际加载成功的节点为准（订阅里的名字可能解析不到）
            loaded = set(core.proxy_names())
            usable = [n for n in nodes if n.name in loaded]
            if not usable:
                raise RuntimeError(
                    "内核没有加载到任何节点。订阅可能已失效或格式不被支持。"
                )
            if len(usable) < len(nodes):
                stage(f"注意：{len(nodes) - len(usable)} 个节点未被内核加载，已跳过")

            stage(f"并发测速 {len(usable)} 个节点…")
            results = speedtest.test_all(
                [(n.name, n.port) for n in usable],
                workers=opts.workers,
                do_speed=opts.speed,
                speed_duration=opts.duration,
                delay_tries=opts.delay_tries,
                delay_timeout=opts.delay_timeout,
                do_exit=opts.exit_info,
                on_done=on_progress,
            )
            elapsed = time.perf_counter() - t_start
            return RunSummary(
                results=results,
                source=source_desc,
                core_version=ver,
                elapsed=elapsed,
                total_nodes=len(usable),
            )
        finally:
            core.stop()
    finally:
        if opts.keep_temp:
            print(f"[nodespeed] 临时目录保留: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
