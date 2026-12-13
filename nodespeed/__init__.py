"""nodespeed —— VPN/代理节点测速工具。

零第三方依赖，只要求本机有 mihomo 内核。
"""

__version__ = "1.0.0"

from .runner import RunOptions, RunSummary, run  # noqa: F401
from .speedtest import Result  # noqa: F401

__all__ = ["RunOptions", "RunSummary", "Result", "run", "__version__"]
