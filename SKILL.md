---
name: browser
description: 用本机受控浏览器（Edge/Chrome，CDP 9225/9235）打开网页、抓登录态页面、下载文件、验证登录态或页面行为。当需要登录后的页面内容、点击填表、批量下载，或用户问「调试浏览器怎么开 / 为什么打不开」时使用。纯读取的网页优先用 web-search skill。
---

# browser

调试浏览器的全部组件就在本目录（`~/.pi/agent/skills/browser/`）。代理出口与 PAC 是可选的，由外部代理工具提供（本机用的是 `C:	ools\proxy`）。

## 目录
| 路径 | 作用 |
|---|---|
| `debug_browser.py` | 唯一编排器（edge/chrome 共用，引擎由 config 与 `BROWSER_ENGINE` 决定） |
| `chrome/debug_browser.py` | Chrome 垫片：设置 `BROWSER_ENGINE=chrome` 后调用上面那个 |
| `browser_cdp.py` | CDP CLI：doctor / tabs / nav / eval / fetch / harvest / check |
| `config.json` / `chrome/config.json` | 浏览器路径、CDP 端口、PAC 地址、代理串 |
| `~/.pi/agent/browser-profiles/edge` / `chrome` | 两个引擎各自的登录态（独立 profile） |
| `启动调试浏览器-Edge.vbs` / `-Chrome.vbs` | 双击入口（桌面快捷方式指向它们） |

## 只读诊断（随时可跑）
```
python ~/.pi/agent/skills/browser/browser_cdp.py doctor
```
返回：`cdp`（浏览器是否在跑）、`proxy_listening`（17890）、`google_via_proxy`。

## 启动（有副作用，先问用户）
```
wscript "%USERPROFILE%\.pi\agent\skills\browser\启动调试浏览器-Edge.vbs"
```
或直接 `python debug_browser.py launch`（Edge）/ `python chrome\debug_browser.py launch`（Chrome）。

启动流程：检查 exe → 找 PAC（8767）→ 有就 `--proxy-pac-url`，没有就退回 `--proxy-server=127.0.0.1:17890`，再没有就直连 → 起独立 profile → 等 CDP → 写 `start.log`。

## 操作
```
python browser_cdp.py tabs                     # 列标签页（work=true 是当前工作页）
python browser_cdp.py nav <url>                # 复用工作页导航，没有才新开
python browser_cdp.py eval "<js>"              # 页面内求值（同一个工作页）
python browser_cdp.py fetch <url> --out <f>    # 同源带 cookie 取字节
python browser_cdp.py harvest <url> --out-dir D  # 真导航 + 原生下载（暂存→校验→原子交付）
python browser_cdp.py harvest <url> --out-dir D --max-bytes 8388608
python browser_cdp.py close                    # 关掉工作页
python browser_cdp.py check <file>             # 校验落盘文件
```

### 标签页纪律

- 默认**复用**上次的工作页（记在 `~/.pi/agent/browser-worktab.json`），没有才复用当前已有页，再没有才新建。
- `--new` 强制新开一个，`--close` 干完关掉；`close` 子命令单独收尾。
- 同一件事（打开→读→点→取）只占一个标签，不要每步 `--new`。
- 冒烟测试固定用 `--new --close`，不碰用户正在看的页面。
默认端点 9225（Edge）；Chrome 用 `--endpoint http://127.0.0.1:9235`。

## 下载落盘规则（harvest）

- **暂存**：浏览器先下到系统临时目录的 `pi-cdp-stash-*`，不直接写目标目录。
- **校验**：大小、头 4096 字节魔数、流式 sha256；HTML 中间页/风控页、空文件、未知类型一律拒绝。
- **体积闸**：`--max-bytes` 默认 64 MB，等待落盘期间边下边量，超限立即中止并清空暂存。
- **交付**：同卷 `os.replace` 原子搬运；跨卷先写同目录 `.pi-part-*` 再 rename。失败时目标目录不会出现半成品。
- **名字**：`--name` 只当文件名用——取末段、剥 Windows 非法字符、去首尾点、限长 120，`..\..\x.pdf` 只会剩下 `x.pdf`。
- 结果里 `staged` / `atomic` / `delivered` / `sha256` / `type` 是读数，可直接当验收证据。

## PAC 与代理的归属（2026-11-26 起）
- `8767` 的 PAC 由 **`C:\tools\proxy\pac.py`** 提供，内容固定指向 `127.0.0.1:17890`。
- 本 skill **不再自己拉起 PAC**。PAC 不在时 `launch` 会降级（先 `--proxy-server`，再直连），并在 `start.log` 里写 WARNING。
- 代理内核没起时 `doctor` 会显示 `proxy(...)=closed`，这是代理那边的问题，不是浏览器坏了。

## 纪律
- 不要用 curl 判出网：本机没有 IPv6 出口，curl 会先试 AAAA 空转 20 秒；用 `doctor` 或 `curl -4`。
- 不要杀用户手动启动的浏览器或内核；端口被占只报错。
- 授权卡层（agent-control）已退役；`use_agent_control` 在配置里默认 false。
- 冒烟：`python smoke.py`。静态检查随时跑；`harvest` 行为检查在没有 CDP 时打 SKIP（不算失败），
  其中假 CDP 那组不依赖浏览器，任何环境都会真跑一遍交付/超限/拒收三条路径。
