"""生成 mihomo 运行配置。

核心思路：把订阅里的 proxies 段原样搬进来，再为每个节点生成一个独立的
mixed listener。节点 -> 端口一一对应，测速时各走各的，才能并发且不串线。

订阅不解析 YAML：只做「顶层段落切分」，把 proxies 段整块搬运，
其余（proxy-groups / rules / dns）全部丢弃。这样零依赖，
且 mihomo 支持的协议与写法都不会被我们解析坏。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# 订阅常见顶层键。proxies 段之后的这些键都是段落边界。
_TOP_KEYS = {
    "proxies", "proxy-groups", "proxy-providers", "rules", "rule-providers",
    "dns", "hosts", "tun", "listeners", "sniffer", "profile", "log",
    "mixed-port", "port", "socks-port", "redir-port", "tproxy-port",
    "allow-lan", "bind-address", "mode", "log-level", "external-controller",
    "external-ui", "secret", "ipv6", "geodata-mode", "geodata-loader",
    "unified-delay", "tcp-concurrent", "find-process-mode", "global-client-fingerprint",
}


@dataclass
class Node:
    name: str
    port: int

    @property
    def label(self) -> str:
        return self.name


def extract_proxies_block(text: str) -> str:
    """从订阅全文中切出 proxies: 段的正文（不含 'proxies:' 这一行）。"""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*proxies\s*:\s*(#.*)?$", line):
            start = i
            break
    if start is None:
        raise ValueError("订阅里找不到 proxies: 段")

    indent = len(lines[start]) - len(lines[start].lstrip())
    body: list[str] = []
    for line in lines[start + 1:]:
        if not line.strip():
            body.append(line)
            continue
        cur = len(line) - len(line.lstrip())
        # 缩进回退到与 proxies 同级（或更浅）=> 段落结束
        if cur <= indent and not line.lstrip().startswith("#"):
            stripped = line.lstrip()
            key = re.match(r"^([A-Za-z][\w-]*)\s*:", stripped)
            if key and key.group(1) in _TOP_KEYS:
                break
            if cur < indent:
                break
        body.append(line)
    return "\n".join(body)


def _yaml_quote(s: str) -> str:
    """单引号转义：YAML 单引号串内 ' 写成 ''。"""
    return "'" + s.replace("'", "''") + "'"


def parse_node_names(proxies_block: str) -> list[str]:
    """从 proxies 段里粗取节点名（仅用于生成 listener，不参与测速判定）。

    支持 flow 写法 `- { name: xxx, ... }` 与 block 写法 `- name: xxx`。
    取不到的节点会被跳过，最终以 mihomo API 返回的名单为准。
    """
    names: list[str] = []
    for raw in proxies_block.splitlines():
        line = raw.strip()
        if not line.startswith("-"):
            continue
        # flow 写法
        m = re.search(r"\{[^}]*\bname\s*:\s*(['\"])(.*?)\1", line)
        if m:
            names.append(m.group(2))
            continue
        m = re.search(r"\{[^}]*\bname\s*:\s*([^,}\s][^,}]*?)\s*[,}]", line)
        if m:
            names.append(m.group(2).strip().strip("'\""))
            continue
        # block 写法
        m = re.match(r"^-\s+name\s*:\s*(.+?)\s*$", line)
        if m:
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1].replace("''", "'")
            names.append(v)
    return names


def build_config(
    subscription_text: str,
    api_port: int,
    base_port: int,
    node_names: list[str] | None = None,
    max_nodes: int = 0,
) -> tuple[str, list[Node]]:
    """生成 mihomo 配置，返回 (yaml 文本, 节点端口映射)。

    参数：
        subscription_text  订阅原文
        api_port           external-controller 端口
        base_port          第一个 listener 端口，后续递增
        node_names         指定要测的节点名；None 表示全部
        max_nodes          限制节点数，0 表示不限
    """
    block = extract_proxies_block(subscription_text)
    names = parse_node_names(block)
    if not names:
        raise ValueError("没解析出任何节点名，订阅可能为空或格式异常")

    if node_names is not None:
        wanted = set(node_names)
        names = [n for n in names if n in wanted]
        if not names:
            raise ValueError("指定的节点名在订阅里都不存在")

    if max_nodes and len(names) > max_nodes:
        names = names[:max_nodes]

    nodes: list[Node] = []
    listeners: list[str] = []
    for i, name in enumerate(names):
        port = base_port + i
        nodes.append(Node(name=name, port=port))
        listeners.append(
            f"  - name: ns{i}\n"
            f"    type: mixed\n"
            f"    port: {port}\n"
            f"    listen: 127.0.0.1\n"
            f"    udp: false\n"
            f"    proxy: {_yaml_quote(name)}\n"
        )

    cfg = (
        f"mixed-port: 0\n"
        f"mode: global\n"
        f"log-level: silent\n"
        f"ipv6: false\n"
        f"external-controller: 127.0.0.1:{api_port}\n"
        f"unified-delay: true\n"
        f"tcp-concurrent: true\n"
        f"proxies:\n"
        f"{block}\n"
        f"listeners:\n"
        f"{''.join(listeners)}"
    )
    return cfg, nodes


def write_config(cfg: str, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 统一 LF，避免 CRLF 触发 YAML 解析边界问题
    p.write_text(cfg, encoding="utf-8", newline="\n")
    return p
