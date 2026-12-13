"""测速引擎。

快的原因：
1. 并发：每个节点一个独立本地端口，线程池同时跑，互不阻塞。
2. 先握手后下载：TCP 握手失败（节点挂了）几百毫秒就判死，
   不必等下载超时。死节点直接跳过下载阶段。
3. 下载限时：默认 3 秒，读满 8MB 或到点即停，不等大文件下完。
4. 预热：下载前先发一次小请求打掉 TLS 握手，避免把握手耗时算进带宽。
"""

from __future__ import annotations

import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Iterable

# 延迟探测目标：用 80 端口明文 HTTP，收到首字节即代表节点已连上目标。
LATENCY_HOSTS = [
    ("www.cloudflare.com", 80),
    ("www.gstatic.com", 80),
    ("www.bing.com", 80),
]

# 延迟探测请求：只要目标回第一个字节就停，负载极小
_HTTP_PROBE = (
    b"GET /cdn-cgi/trace HTTP/1.1\r\n"
    b"Host: www.cloudflare.com\r\n"
    b"User-Agent: Mozilla/5.0\r\n"
    b"Connection: close\r\n\r\n"
)

# 下载测速地址，按出口地区分两组。
#
# 源是实测筛出来的（经日本出口节点逐个验证）：
#   nodejs.org        可用，1.19 Mbps —— 全球组首选
#   speed.cloudflare  可用，0.81 Mbps，但并发时会 429 限流
#   阿里云 / 中科大 / 南大 / 清华镜像  经海外节点全部 TLS 握手超时
#   tele2 / google / jetbrains         超时
#   github release    302 到 release-assets.githubusercontent.com，可用但链路长
#
# 所以海外节点只能靠 nodejs + cloudflare 两个源，务必保留多源轮换与限流冷却。
DOWNLOAD_URLS_GLOBAL = [
    "https://nodejs.org/dist/v22.9.0/node-v22.9.0-x64.msi",
    "https://speed.cloudflare.com/__down?bytes=20000000",
    "https://mirrors.aliyun.com/ubuntu-releases/24.04/ubuntu-24.04-live-server-amd64.iso",
]
DOWNLOAD_URLS_CN = [
    "https://mirrors.aliyun.com/ubuntu-releases/24.04/ubuntu-24.04-live-server-amd64.iso",
    "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/24.04/ubuntu-24.04-live-server-amd64.iso",
    "https://nodejs.org/dist/v22.9.0/node-v22.9.0-x64.msi",
    "https://speed.cloudflare.com/__down?bytes=20000000",
]

# 出口在大陆才用国内镜像优先，其余一律全球源优先。
# HK 归到全球组：实测 HK 出口走国内镜像返回 403。
_CN_REGIONS = {"CN"}


def pick_download_urls(region: str) -> list[str]:
    return DOWNLOAD_URLS_CN if region.upper() in _CN_REGIONS else DOWNLOAD_URLS_GLOBAL


class _RateLimited(Exception):
    """下载源返回 429。"""


# 被限流的源及其冷却截止时间（单调时钟）。跨线程共享，
# 让同批节点不必重复撞同一面墙。
_COOLING: dict[str, float] = {}
_COOL_LOCK = threading.Lock()
_COOL_SECONDS = 20.0


def _cool_down(url: str) -> None:
    with _COOL_LOCK:
        _COOLING[_cool_key(url)] = time.monotonic() + _COOL_SECONDS


def _is_cooling(url: str) -> bool:
    key = _cool_key(url)
    with _COOL_LOCK:
        until = _COOLING.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            _COOLING.pop(key, None)
            return False
        return True


def _cool_key(url: str) -> str:
    """按主机记冷却：同主机的不同路径通常共享限流额度。"""
    from urllib.parse import urlsplit

    return urlsplit(url).hostname or url


def reset_cooling() -> None:
    """清空限流冷却（新一轮测速开始时调用）。"""
    with _COOL_LOCK:
        _COOLING.clear()


@dataclass
class Result:
    name: str
    port: int
    alive: bool = False
    delay_ms: float | None = None      # TCP 握手延迟（多次取中位）
    jitter_ms: float | None = None     # 延迟抖动（最大-最小）
    loss: float = 0.0                  # 丢包率 0~1
    speed_mbps: float | None = None    # 下载速度 Mbps
    ip: str = ""                       # 出口 IP
    region: str = ""                   # 出口地区
    error: str = ""
    samples: list[float] = field(default_factory=list)

    @property
    def status(self) -> str:
        if not self.alive:
            return "超时"
        if self.speed_mbps is None:
            return "仅延迟"
        return "正常"


# ---------------------------------------------------------------- 代理拨号

def _proxy_connect(proxy_port: int, host: str, port: int, timeout: float) -> socket.socket:
    """通过本地 HTTP 代理建立到 host:port 的隧道（CONNECT）。"""
    s = socket.create_connection(("127.0.0.1", proxy_port), timeout=timeout)
    s.settimeout(timeout)
    req = (
        f"CONNECT {host}:{port} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Proxy-Connection: keep-alive\r\n\r\n"
    )
    s.sendall(req.encode())
    # 读响应头
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(1024)
        if not chunk:
            s.close()
            raise ConnectionError("代理提前关闭")
        buf += chunk
        if len(buf) > 8192:
            s.close()
            raise ConnectionError("代理响应头过长")
    head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    code = head.split(" ", 2)[1] if " " in head else ""
    if not code.startswith("2"):
        s.close()
        raise ConnectionError(f"CONNECT {code or '?'}")
    return s


def _tls_wrap(sock: socket.socket, host: str, timeout: float) -> ssl.SSLSocket:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx.wrap_socket(sock, server_hostname=host, do_handshake_on_connect=True)


# ---------------------------------------------------------------- 延迟

def measure_delay(
    proxy_port: int,
    tries: int = 3,
    timeout: float = 4.0,
    hosts: Iterable[tuple[str, int]] = LATENCY_HOSTS,
) -> tuple[float | None, float | None, float, str]:
    """测端到端延迟（本地 → 节点 → 目标服务器）。

    计时终点是「CONNECT 之后收到目标服务器的第一个字节」。

    为什么不用 CONNECT 响应：mihomo 的 listener 对 CONNECT 立即应答（实测 0ms），
    那时节点未必连上目标，测出来全是 0~1ms 的假数据。
    为什么不用 TLS 握手：握手含证书交换与多次往返，比真实首字节慢得多
    （实测同一节点 TLS 1379ms，首字节远低于此），会高估延迟。

    死节点快速失败：总尝试次数有硬上限（tries * 2），且单个目标失败后
    立刻换下一个目标，不在死目标上耗满 timeout。否则一个死节点能拖
    timeout × 目标数 × 次数，20 多秒就出去了。

    返回 (中位延迟ms, 抖动ms, 丢包率, 错误信息)。成功任一目标即视为存活。
    """
    hosts = list(hosts)
    samples: list[float] = []
    attempts = 0
    max_attempts = max(1, tries * 2)
    last_err = ""

    for host, port in hosts:
        if len(samples) >= tries or attempts >= max_attempts:
            break
        for _ in range(tries):
            if len(samples) >= tries or attempts >= max_attempts:
                break
            attempts += 1
            t0 = time.perf_counter()
            try:
                s = _proxy_connect(proxy_port, host, port, timeout)
                # 计时起点是 CONNECT 发出前，终点是目标服务器首字节到达
                s.sendall(_HTTP_PROBE)
                data = s.recv(1)
                dt = (time.perf_counter() - t0) * 1000
                s.close()
                if not data:
                    raise ConnectionError("目标无响应")
                samples.append(dt)
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {str(e)[:60]}"
                break  # 这个目标不行，立刻换下一个，不耗满次数

    if not samples:
        return None, None, 1.0, last_err or "全部超时"

    samples.sort()
    mid = samples[len(samples) // 2]
    jitter = samples[-1] - samples[0]
    loss = max(0.0, 1.0 - len(samples) / max(1, attempts))
    return round(mid, 1), round(jitter, 1), round(loss, 3), ""


# ---------------------------------------------------------------- 下载

def measure_speed(
    proxy_port: int,
    duration: float = 3.0,
    max_bytes: int = 8 * 1024 * 1024,
    urls: Iterable[str] | None = None,
    timeout: float = 5.0,
) -> tuple[float | None, str]:
    """测下载速度，返回 (Mbps, 错误信息)。

    单个源失败立刻换下一个，不在死源上耗满超时。
    自动跟随 301/302/307/308 重定向。
    撞到 429 限流的源会被记入全局冷却，同批其他节点直接跳过，
    避免整批节点重复撞同一面墙、白白浪费时间。
    """
    if urls is None:
        urls = DOWNLOAD_URLS_GLOBAL
    last_err = ""
    tried = 0
    for url in urls:
        if _is_cooling(url):
            continue
        tried += 1
        try:
            res = _download_once(proxy_port, url, duration, max_bytes, timeout)
            # 重定向：跟到最终地址再测
            hops = 0
            while isinstance(res, str) and hops < 3:
                url = res
                hops += 1
                res = _download_once(proxy_port, url, duration, max_bytes, timeout)
            if isinstance(res, tuple):
                return res
            if isinstance(res, str):
                last_err = f"重定向过多: {res[:50]}"
        except _RateLimited as e:
            _cool_down(url)
            last_err = f"限流: {e}"
            continue
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {str(e)[:60]}"
            continue
    if tried == 0:
        return None, "下载源全部处于限流冷却中，稍后重试"
    return None, last_err or "下载失败"


def _download_once(
    proxy_port: int,
    url: str,
    duration: float,
    max_bytes: int,
    timeout: float,
) -> tuple[float | None, str] | str | None:
    """跑一次下载。返回 (Mbps, 错误) / 重定向 URL / None(数据不足重试)。"""
    host, port, path, use_tls = _split_url(url)
    s = _proxy_connect(proxy_port, host, port, timeout)
    if use_tls:
        s = _tls_wrap(s, host, timeout)
    s.settimeout(timeout)

    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"User-Agent: Mozilla/5.0\r\n"
        f"Accept: */*\r\n"
        f"Connection: close\r\n\r\n"
    )
    s.sendall(req.encode())

    # 读掉响应头
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            s.close()
            raise ConnectionError("无响应")
        buf += chunk
        if len(buf) > 65536:
            s.close()
            raise ConnectionError("响应头过长")
    head, rest = buf.split(b"\r\n\r\n", 1)
    head_text = head.decode("latin-1", "replace")
    parts = head_text.split(" ", 2)
    status = parts[1] if len(parts) > 1 else ""

    # 重定向：返回 Location 让上层跟随
    if status.startswith("3"):
        loc = ""
        for line in head_text.split("\r\n")[1:]:
            if line.lower().startswith("location:"):
                loc = line.split(":", 1)[1].strip()
                break
        s.close()
        if not loc:
            raise ConnectionError(f"HTTP {status} 无 Location")
        if loc.startswith("/"):
            loc = f"{'https' if use_tls else 'http'}://{host}{loc}"
        return loc

    if status == "429":
        s.close()
        raise _RateLimited(f"HTTP 429 from {host}")
    if not status.startswith("2"):
        s.close()
        raise ConnectionError(f"HTTP {status}")

    # 预热：先读 64KB 不计时，打掉慢启动
    got = len(rest)
    while got < 65536:
        chunk = s.recv(65536)
        if not chunk:
            break
        got += len(chunk)

    t0 = time.perf_counter()
    total = got
    while total < max_bytes:
        if time.perf_counter() - t0 > duration:
            break
        chunk = s.recv(131072)
        if not chunk:
            break
        total += len(chunk)
    dt = time.perf_counter() - t0
    s.close()

    if dt <= 0.05:
        return None
    # 预热阶段的数据不计入，避免把慢启动算成带宽
    counted = max(0, total - 65536)
    mbps = (counted * 8) / (dt * 1_000_000)
    return round(mbps, 2), ""


def _split_url(url: str) -> tuple[str, int, str, bool]:
    from urllib.parse import urlsplit

    u = urlsplit(url)
    use_tls = u.scheme == "https"
    port = u.port or (443 if use_tls else 80)
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    return u.hostname or "", port, path, use_tls


# ---------------------------------------------------------------- 出口信息

def probe_exit(proxy_port: int, timeout: float = 5.0) -> tuple[str, str]:
    """取出口 IP 与地区。失败返回空串，不影响主流程。"""
    for url in ("https://ipinfo.io/json", "http://ip-api.com/json/?fields=query,countryCode"):
        try:
            body = _http_get_text(proxy_port, url, timeout)
            if not body:
                continue
            if url.startswith("https://ipinfo"):
                ip = _json_field(body, "ip")
                cc = _json_field(body, "country")
            else:
                ip = _json_field(body, "query")
                cc = _json_field(body, "countryCode")
            if ip:
                return ip, cc or ""
        except Exception:  # noqa: BLE001
            continue
    return "", ""


def _http_get_text(proxy_port: int, url: str, timeout: float, hops: int = 0) -> str:
    """经代理取文本响应，跟随重定向。"""
    if hops > 3:
        return ""
    host, port, path, use_tls = _split_url(url)
    s = _proxy_connect(proxy_port, host, port, timeout)
    if use_tls:
        s = _tls_wrap(s, host, timeout)
    s.settimeout(timeout)
    s.sendall(
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
        f"User-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n".encode()
    )
    raw = b""
    while len(raw) < 32768:
        chunk = s.recv(8192)
        if not chunk:
            break
        raw += chunk
    s.close()

    head, _, body = raw.partition(b"\r\n\r\n")
    head_text = head.decode("latin-1", "replace")
    parts = head_text.split(" ", 2)
    status = parts[1] if len(parts) > 1 else ""

    if status.startswith("3"):
        loc = ""
        for line in head_text.split("\r\n")[1:]:
            if line.lower().startswith("location:"):
                loc = line.split(":", 1)[1].strip()
                break
        if not loc:
            return ""
        if loc.startswith("/"):
            loc = f"{'https' if use_tls else 'http'}://{host}{loc}"
        return _http_get_text(proxy_port, loc, timeout, hops + 1)

    if not status.startswith("2"):
        return ""
    return body.decode("utf-8", "replace")


def _json_field(body: str, key: str) -> str:
    import json

    try:
        return str(json.loads(body).get(key, "") or "")
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- 组合

def test_node(
    name: str,
    port: int,
    delay_tries: int = 2,
    delay_timeout: float = 2.5,
    do_speed: bool = True,
    speed_duration: float = 3.0,
    do_exit: bool = True,
) -> Result:
    """测单个节点。

    延迟先行：死了直接返回，不浪费后续开销。
    存活后「出口 IP」与「下载测速」并行跑，两段各自都要走一遍代理握手，
    串行会让单节点耗时翻倍。
    """
    r = Result(name=name, port=port)
    delay, jitter, loss, err = measure_delay(port, tries=delay_tries, timeout=delay_timeout)
    if delay is None:
        r.error = err
        return r

    r.alive = True
    r.delay_ms = delay
    r.jitter_ms = jitter
    r.loss = loss
    r.samples = [delay]

    # 先查出口地区：下载源要按地区选，否则测出来不是节点真实带宽
    if do_exit:
        r.ip, r.region = probe_exit(port)

    if do_speed:
        mbps, serr = measure_speed(port, duration=speed_duration, urls=pick_download_urls(r.region))
        r.speed_mbps = mbps
        if mbps is None and not r.error:
            r.error = serr
    return r


def test_all(
    nodes: list[tuple[str, int]],
    workers: int = 16,
    do_speed: bool = True,
    speed_duration: float = 3.0,
    delay_tries: int = 3,
    delay_timeout: float = 4.0,
    do_exit: bool = True,
    on_done: Callable[[Result, int, int], None] | None = None,
) -> list[Result]:
    """并发测速。nodes 为 [(节点名, 本地端口), ...]。

    on_done(result, done, total) 每完成一个节点回调一次，用于界面进度。
    """
    results: list[Result] = []
    total = len(nodes)
    if not total:
        return results

    # 新一轮测速：清空上一轮遗留的限流冷却
    reset_cooling()

    workers = max(1, min(workers, total))
    # 下载阶段单独限流。延迟探测是轻量握手，可以高并发；
    # 下载持续吃带宽，节点一多就把彼此挤成 TLS 握手超时。
    # 实测 19 节点全量下载时，大批节点握手超时、一个速度都测不出；
    # 而低并发下同一批节点能正常测出 1 Mbps 左右。
    speed_sem = threading.Semaphore(max(1, min(workers, _SPEED_WORKERS_CAP)))

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {
            ex.submit(
                _test_node_limited, name, port, delay_tries, delay_timeout,
                do_speed, speed_duration, do_exit, speed_sem,
            ): name
            for name, port in nodes
        }
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                res = fut.result()
            except Exception as e:  # noqa: BLE001
                res = Result(name=futs[fut], port=0, error=f"测速异常: {e}")
            results.append(res)
            if on_done:
                try:
                    on_done(res, i, total)
                except Exception:  # noqa: BLE001 - 回调异常不能影响测速
                    pass
    return results


# 下载阶段最大并发。
# 实测压到 6 会让总耗时从 30s 涨到 49s，且不能避免 429。
# 429 的真正原因是同一源被多个节点同时打，与并发数关系不大；
# 应对方式是源冷却 + 多源轮换，不是压并发。
# 保持与延迟阶段同等并发，让整体耗时最短。
_SPEED_WORKERS_CAP = 16


def _test_node_limited(
    name: str,
    port: int,
    delay_tries: int,
    delay_timeout: float,
    do_speed: bool,
    speed_duration: float,
    do_exit: bool,
    speed_sem: threading.Semaphore,
) -> Result:
    """测单节点，下载阶段受信号量限制。"""
    r = Result(name=name, port=port)
    delay, jitter, loss, err = measure_delay(port, tries=delay_tries, timeout=delay_timeout)
    if delay is None:
        r.error = err
        return r

    r.alive = True
    r.delay_ms = delay
    r.jitter_ms = jitter
    r.loss = loss
    r.samples = [delay]

    # 先查出口地区：下载源要按地区选，否则测出来不是节点真实带宽
    if do_exit:
        r.ip, r.region = probe_exit(port)

    if do_speed:
        with speed_sem:
            mbps, serr = measure_speed(
                port, duration=speed_duration, urls=pick_download_urls(r.region)
            )
        r.speed_mbps = mbps
        if mbps is None and not r.error:
            r.error = serr
    return r


def sort_results(results: list[Result], key: str = "speed") -> list[Result]:
    """排序。speed/delay 默认好的在前，name 按字符串。"""
    def k(r: Result):
        if key == "delay":
            return (r.delay_ms is None, r.delay_ms or 0)
        if key == "name":
            return r.name
        return (r.speed_mbps is None, -(r.speed_mbps or 0))

    return sorted(results, key=k)
