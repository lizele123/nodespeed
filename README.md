# nodespeed

并发测 VPN / 代理节点的延迟与下载速度。每个节点走独立本地端口，互不串线。

**零第三方依赖**——只用 Python 标准库，clone 下来直接跑。

## 特点

- **快**：节点并发测，死节点几百毫秒就判掉，不等超时。
  实测 19 节点：只测延迟 9 秒，延迟+下载+出口 IP 全量 35 秒。
- **不干扰现有环境**：独立内核实例、独立端口。你正在用的 Clash Verge 不受影响。
- **零依赖**：只用 Python 标准库，不需要 `pip install`。
- **格式通吃**：订阅原样交给 mihomo 解析，不自己解析 YAML。mihomo 支持的协议都支持。
- **数据真实**：
  - 延迟计时到「目标服务器首字节」，不是代理的 CONNECT 应答（那个恒为 0ms，是假数据）。
  - 下载源按出口地区选，多源轮换 + 限流冷却，避免单一源被 429 打爆。
  - 下载前预热 64KB，把慢启动排除在带宽计算之外。

## 下载（免装 Python）

**Windows 单文件 exe**：[nodespeed-win64.exe](https://github.com/lizele123/nodespeed/releases/download/v0.2.0/nodespeed-win64.exe)（8.5 MB，Win10/11 x64）

双击 → 浏览器自动打开 → 测速自动开始，结果实时显示。

Release 页：https://github.com/lizele123/nodespeed/releases

## 依赖

1. mihomo 内核（exe 和源码都需要）
   - 已装 Clash Verge → 自动找到，不用管
   - 或下载内核放到 `bin/mihomo.exe`（[mihomo releases](https://github.com/MetaCubeX/mihomo/releases)）
   - 或 `--core <路径>` / 环境变量 `MIHOMO_BIN`
2. 只有跑源码才需要 Python 3.9+；exe 不需要

## 用法

```bash
# 最简：自动读取 Clash Verge 的订阅并测速
python -m nodespeed

# 浏览器图形界面
python -m nodespeed --gui

# 只测延迟（最快，几秒出结果）
python -m nodespeed --no-speed

# 指定订阅文件或链接
python -m nodespeed --sub my-sub.yaml
python -m nodespeed --sub https://example.com/sub

# 缩短下载采样，总耗时更短
python -m nodespeed --duration 2

# 只测指定节点
python -m nodespeed --only "🇯🇵日本 01,🇺🇸美国 01"

# 导出 JSON
python -m nodespeed --json > result.json
```

## 输出示例

```
订阅: Clash Verge 本地订阅 xxx.yaml  |  内核: mihomo v1.19.33
#   节点                    延迟      抖动     丢包  速度       出口 IP         地区  状态  备注
──────────────────────────────────────────────────────────────────────────────────────────────
1   🇯🇵日本 05 | 高级专线    2024 ms   1584 ms  0%   1.2 Mbps   212.135.214.8   JP    正常  —
2   🇺🇸美国 01 | 专线        688 ms    24 ms    0%   0.9 Mbps   157.254.23.2   HK    正常  —
3   🇭🇰香港 01 | 高级专线    —         —        —    —          —               —     超时  TimeoutError: timed out

可用 15/19  |  耗时 35.6s  |  最快 🇯🇵日本 05 1.2 Mbps  |  最低延迟 🇯🇵日本 05 847 ms
```

> 「备注」列显示具体失败原因，便于区分限流、拒绝和超时。

## 参数

| 参数 | 说明 | 默认 |
|---|---|---|
| `--sub` | 订阅来源：文件 / URL / `-` 标准输入 | 自动读 Clash Verge |
| `--gui` | 启动浏览器界面 | — |
| `--port` | GUI 端口 | 8787 |
| `--no-open` | GUI 不自动开浏览器 | — |
| `-w, --workers` | 并发数 | 32 |
| `--no-speed` | 只测延迟 | — |
| `--duration` | 下载采样秒数 | 3 |
| `--tries` | 延迟采样次数 | 2 |
| `--timeout` | 单次握手超时秒 | 2.5 |
| `--no-exit` | 不查出口 IP（更快） | — |
| `--max-nodes` | 最多测几个节点 | 0 不限 |
| `--only` | 只测这些节点，逗号分隔 | — |
| `--sort` | `speed` / `delay` / `name` | speed |
| `--core` | 指定内核路径 | 自动 |
| `--json` | 输出 JSON | — |
| `--keep-temp` | 保留临时目录（排错） | — |

## 工作原理

```
订阅 yaml ──> 提取 proxies 段 ──> 生成配置：每个节点一个 mixed listener
                                          │
                                   启动独立 mihomo 实例
                                          │
                    ┌─────────────────────┼─────────────────────┐
                 端口 20001            端口 20002            端口 20003
                    │                     │                     │
                香港 01                日本 01                美国 01
                    └─────────────────────┼─────────────────────┘
                                   线程池并发测速
```

关键点：节点和端口一一绑定，所以可以放心并发，不会出现「测 A 走了 B」的串线。

测速分两段：
1. **延迟** — 通过代理向目标发 HTTP 请求，计时到收到首字节。失败即判死，立刻跳过。
2. **下载** — 只对存活节点测。先查出口地区选下载源，预热后采样 2~3 秒。

## 常见问题

**Q: 提示找不到内核**
装 Clash Verge，或下 mihomo 放到 `bin/`，或用 `--core` 指定。

**Q: 所有节点都超时**
先确认订阅没过期。工具只做测速，不会替你修节点。

**Q: 状态显示「仅延迟」且备注有错误**
节点活着但下载源不通。看备注列的具体错误：
- `HTTP 429` — 下载源限流，会自动冷却换源
- `HTTP 403` — 源拒绝该出口 IP
- `TimeoutError` — 该源经这个节点访问超时

下载源是实测筛选的（见 `speedtest.py` 顶部注释），不同网络环境可能需要调整。
换源只需改 `DOWNLOAD_URLS_GLOBAL` / `DOWNLOAD_URLS_CN` 两个列表。

**Q: 速度比预期低**
节点本身限速、或机场超售。工具测的是真实带宽。可以对照直连同一下载源验证：
`curl -o /dev/null -w "%{speed_download}" <下载源URL>`

**Q: 会不会影响正在用的 Clash Verge**
不会。工具用独立工作目录、独立端口、独立进程，测完自动清理。

**Q: 出口地区和节点名不符**
正常。机场常把节点套中转，例如名字叫「美国」但出口 IP 归属香港。
工具显示的是真实出口地区，不是节点名。

## 自己打包 exe

```bash
pip install pyinstaller
python -m PyInstaller nodespeed.spec --noconfirm
# 产物：dist/节点测速.exe
```

`nodespeed.spec` 已排除 tkinter/numpy/pandas 等大库，单文件 8.5 MB。

## License

MIT
