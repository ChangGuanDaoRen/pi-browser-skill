# agent-browser — 受控调试浏览器（CDP + MCP）

给 agent 用的**受控调试浏览器**：Edge 与 Chrome 共用一套编排器，独立 profile、独立调试端口，通过 CDP 操作，并以 **MCP stdio 服务**暴露给多个 agent。

配套 skill 只是指针：`~/.pi/agent/skills/browser/SKILL.md`（pi 启动时加载）。
仓库里的 `SKILL.md` 就是这份指针文件；新机器上 `cp SKILL.md ~/.pi/agent/skills/browser/` 即可。

## 来源

| 项 | 值 |
|---|---|
| 上游 | https://github.com/ChangGuanDaoRen/pi-browser-skill （自研，原放 `~/.pi/agent/skills/browser`） |
| 迁移 | 2026-12-02 移到 `C:\tools` 统一管理，并改造为 MCP 服务 + 多 owner 标签隔离 |
| 许可证 | MIT（见 `LICENSE`） |
| 依赖 | Python 3（仅标准库 + `websocket-client`）、Edge 或 Chrome |

## 布局

| 路径 | 作用 |
|---|---|
| `mcp_server.py` | **MCP stdio 服务**（agent 的唯一入口，工具：doctor/launch/tabs/nav/eval/fetch/harvest/check/close/quit） |
| `browser_cdp.py` | CDP CLI（MCP 与手工调试共用同一份实现） |
| `browser_owner.py` | owner 标签归属与端点锁 |
| `debug_browser.py` | 启动器（起浏览器、选 PAC/代理、等 CDP、写 `start.log`） |
| `chrome/debug_browser.py` | Chrome 垫片：设 `BROWSER_ENGINE=chrome` 后转调上面的实现 |
| `config.json` / `chrome/config.json` | 浏览器路径、CDP 端口（9225/9235）、PAC、代理串 |
| `profiles/edge` `profiles/chrome` | 两套登录态，**独立于日常浏览器**，删掉等于所有登录重来 |
| `proxy.pac` | 分流策略副本；运行期 PAC 由 `C:\tools\proxy` 的 8767 提供 |
| `启动调试浏览器-*.vbs` | 双击入口（`C:\可执行\Edge调试.lnk` / `Chrome调试.lnk` 指向这里） |
| `start.log` | 每次启动的检查与降级记录 |
| `smoke.py` | 自检（静态 + 假 CDP 行为 + 真机行为） |

## 注册为 MCP（pi）

`~/.pi/agent/mcp.json`：

```json
"browser": {
  "command": "C:/Users/ChangGuanDaoRen/scoop/apps/python313/current/python.exe",
  "args": ["C:/tools/agent-browser/mcp_server.py"],
  "exposure": "direct",
  "timeout": 300,
  "description": "受控调试浏览器（Edge/Chrome + CDP）：开页、读页、点填、下载"
}
```

其它 agent 只要支持 stdio MCP，用同样的 command/args 接即可。

## 多 agent 怎么不打架

- 每个 agent 连进来时自报 `clientInfo.name`，它就是自己的 **owner**，工具参数里也可显式传 `owner`。
- 选页顺序：**自己名下的工作页** → 没人认领的页 → 新建。别的 owner 的页不会被顶掉。
- 归属状态在 `%USERPROFILE%\browser-state\owners\<端点>\<owner>.json`；同名 owner 的并发调用靠端点锁排队（30 秒超时）。
- `--tab <id>` 显式指定即接管该页归属。`close` 只关自己名下的页。

## 手工 CLI

```bat
python browser_cdp.py doctor
python browser_cdp.py tabs
python browser_cdp.py nav https://example.com --new
python browser_cdp.py eval "document.title"
python browser_cdp.py fetch https://example.com/a.pdf --out a.pdf
python browser_cdp.py harvest https://example.com/big.zip --out-dir .\dl --max-bytes 8388608
python browser_cdp.py close
python browser_cdp.py quit
```

`python debug_browser.py launch` / `wscript 启动调试浏览器-Edge.vbs`，Chrome 把 `debug_browser.py` 换 `chrome\debug_browser.py`。

## 下载落盘规则（harvest）

暂存到系统临时目录的 `pi-cdp-stash-*` → 校验大小/头 4096 字节魔数/流式 sha256 → 体积闸（`--max-bytes`，默认 64 MB）→ 同卷 `os.replace` 原子交付，跨卷写 `.pi-part-*` 再 rename。HTML 中间页、空文件、未知类型一律拒绝，失败时目标目录没有半成品。

## 更新

```
cd C:\tools\agent-browser && git pull
python smoke.py
```

改过 `debug_browser.py`、`proxy.pac` 或端口后必须跑一遍 `smoke.py`，并在 `start.log` 里看有没有 WARNING。

## 卸载

1. 关掉调试浏览器窗口（或 `python browser_cdp.py quit`）。
2. 从 `~/.pi/agent/mcp.json` 删掉 `browser` 条目并 `/reload`。
3. 删掉本目录；删掉 `%USERPROFILE%\browser-state`；删掉 `C:\可执行\Edge调试.lnk`、`Chrome调试.lnk`。
4. 想保住登录态就把 `profiles\` 先复制出去。

## 纪律

- 不要杀用户手动启动的浏览器或代理内核；端口被占只报错。
- 出网判定用 `doctor`，别用 curl（本机没有 IPv6 出口，curl 会先空转 20 秒）。
- 纯文本抓取优先 `web-search` skill，浏览器只用于登录态 / 点击填表 / 下载。
