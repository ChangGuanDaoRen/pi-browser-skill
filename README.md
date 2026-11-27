# pi-browser-skill

给 [pi](https://pi.dev) 用的**受控调试浏览器**：一个独立 profile、一个 CDP 端口，Edge 与 Chrome 共用一套编排器。
纯 Python 标准库 + 一个 `websocket-client`。

## 它解决什么问题

- **独立 profile**：不碰你日常浏览器的登录态；Chrome 136+ 也不允许在默认 profile 上开 CDP。
- **一个编排器管两个引擎**：`debug_browser.py` 是唯一实现，`chrome/debug_browser.py` 只是 20 行垫片。
- **一句话启动**：双击 `.vbs` → 起浏览器 → 等 CDP → 写日志。
- **CLI 操作**：`browser_cdp.py` 提供 `doctor / tabs / nav / eval / fetch / harvest / check`，比手搓 websocket 快。
- **代理可降级**：有 PAC（8767）就用 PAC；没有就退回 `--proxy-server`；再没有就直连，并在日志里写明。

## 安装

```bat
git clone https://github.com/ChangGuanDaoRen/pi-browser-skill "%USERPROFILE%\.pi\agent\skills\browser"
pip install websocket-client
```

pi 启动时会把这个目录识别成一个 skill（`SKILL.md` 里的 description 决定何时加载）。

## 配置

两个引擎各一份 `config.json`：

| 字段 | 说明 |
|---|---|
| `name` | 引擎标识（`edge-debug` / `chrome-debug`） |
| `browser_exe` | 浏览器可执行文件路径 |
| `cdp_port` | CDP 端口，Edge 用 9225，Chrome 用 9235 |
| `pac_url` / `pac_port` | 可选的分流 PAC；不可用会自动降级 |
| `proxy_server` | 降级时用的 HTTP 代理，例如 `127.0.0.1:17890` |

profile 默认放在 `~/.pi/agent/browser-profiles/<engine>`，可以用 `user_data_dir` 覆盖。

## 用法

```bat
:: 启动（会打开一个浏览器窗口）
wscript "启动调试浏览器-Edge.vbs"
wscript "启动调试浏览器-Chrome.vbs"

:: 或者直接跑
python debug_browser.py launch
python chrome\debug_browser.py launch

:: 诊断
python debug_browser.py doctor
python browser_cdp.py doctor

:: 操作
python browser_cdp.py tabs
python browser_cdp.py nav https://example.com
python browser_cdp.py eval "document.title"
python browser_cdp.py fetch https://example.com/api --out out.bin
python browser_cdp.py harvest https://example.com/file.pdf --out-dir .\downloads
python browser_cdp.py harvest https://example.com/big.zip --out-dir .\downloads --max-bytes 8388608
```

Chrome 引擎用 `--endpoint http://127.0.0.1:9235` 指定端口。

### 标签页纪律

默认复用上次的工作页（`~/.pi/agent/browser-worktab.json` 记着它的 id），没有才复用当前已有页，
再没有才新建。`--new` 强制新开，`--close` 干完关掉，`close` 子命令单独收尾。
同一件事只占一个标签，不会越开越多。

### harvest 的落盘保证

- 浏览器先下到系统临时目录的 `pi-cdp-stash-*`，不直接写目标目录。
- 落盘后校验：头 4096 字节魔数 + 流式 sha256；HTML 风控页、空文件、未知类型都拒绝。
- `--max-bytes` 默认 64 MB，边下边量，超限立即中止并清空暂存。
- 交付用同卷 `os.replace`；跨卷先写 `.pi-part-*` 再 rename，失败不留半成品。
- `--name` 会消毒（取末段、剥非法字符、去首尾点、限长 120），`..\..\x.pdf` 只剩 `x.pdf`。

## 依赖

- Windows（用了 `ctypes`/`winreg` 的少量 Windows 分支；其他平台未验证）
- Python 3.10+
- `websocket-client`（只有 `browser_cdp.py` 的 CDP 命令需要；`doctor` 不需要）

## 显式的不做

- 不杀任何已有进程：端口被占只报错，让你自己关。
- 不改系统代理、不动注册表。
- 不内置授权卡/守护进程（早期版本有，已移除；权限交给宿主 agent 的确认机制）。
- 不传 `--remote-allow-origins=*`：CDP 能执行任意 JS、读带登录态的页面，通配 Origin 等于把它开放给任意网页源。

## 许可

MIT，见 `LICENSE`。
