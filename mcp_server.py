#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""mcp_server — agent-browser 的 MCP stdio 服务（多 agent 共用同一个调试浏览器）。

协议要点（MCP / JSON-RPC 2.0 over stdio），与 C:\\my\\memory\\engine\\src\\mcp-server.mjs 同款：
  · stdin 一行一个 JSON-RPC 消息，stdout 一行一个 JSON 响应，绝无其他输出；
  · 调试信息一律走 stderr；
  · 带 id 的请求必须回一条；通知（无 id）绝不回；
  · 坏 JSON → -32700；未知方法 → -32601；参数不合法 → -32602；
  · 任何内部异常都收敛成错误响应，进程不崩。

为什么每个工具调用都起一个子进程（2026-12-02 改造）：
  · Python 线程杀不掉，超时后它还在动浏览器；
  · `contextlib.redirect_stdout` 改的是进程级 sys.stdout，后台线程没退出时
    MCP 主线程写响应会被导向那个 StringIO，stdio 协议就乱了。
  改成 subprocess + `subprocess.run(timeout=)`：超时真杀，stdout 天然隔离，
  顺带不必再摆弄 sys.argv / 环境变量。代价是每次调用多一次 Python 启动（约 0.15 s）。

归属（owner）优先级：工具参数 owner > 环境变量 BROWSER_OWNER > initialize 的
clientInfo.name > "default"。clientInfo.name 只是「客户端实现名」，多个 pi 实例会撞车，
真正需要区分身份时用环境变量或显式参数。owner 是协作标签，不是安全隔离：
tabs 能看全部页，`--tab` 能接管别人的页，quit 能关整个浏览器。
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "browser_cdp.py")
LAUNCH = {"edge": os.path.join(HERE, "debug_browser.py"),
          "chrome": os.path.join(HERE, "chrome", "debug_browser.py")}

SERVER_NAME = "agent-browser"
SERVER_VERSION = "1.1.0"
LATEST_PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOL_VERSIONS = [LATEST_PROTOCOL_VERSION, "2025-11-25", "2025-06-18",
                               "2025-03-26", "2024-11-05"]
MAX_BYTES_CAP = 64 << 20  # MCP 层硬上限：文档说「只能往小调」就真拦住

STATE = {"owner": None, "client": None}

# 单个工具的最长执行秒数（子进程会被真杀掉）。harvest 要等浏览器下载，给足余量。
TOOL_TIMEOUT = {
    "doctor": 40, "launch": 120, "tabs": 30, "nav": 100, "eval": 70,
    "fetch": 160, "harvest": 200, "check": 60, "close": 40, "quit": 40,
}


def log(*args):
    try:
        sys.stderr.write("[mcp-server] " + " ".join(str(a) for a in args) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _endpoint(args: dict) -> str:
    return (args.get("endpoint") or os.environ.get("BROWSER_CDP")
            or "http://127.0.0.1:9225").rstrip("/")


def _owner_for(args: dict) -> str:
    import browser_owner as O
    return O.normalize_owner(args.get("owner") or STATE["owner"] or O.current_owner())


def _run_cli(argv: list, timeout: float, env_extra: dict | None = None) -> dict:
    """跑 CLI 子进程；超时就杀。返回 {exit, data, text, stderr}。"""
    env = dict(os.environ)
    env["BROWSER_OWNER"] = _owner_for({})
    if env_extra:
        env.update(env_extra)
    try:
        p = subprocess.run([sys.executable, *argv], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           cwd=HERE, env=env)
    except subprocess.TimeoutExpired as e:
        err = {"ok": False, "error": f"timeout after {timeout:.0f}s",
               "hint": "子进程已杀；页面可能停在半途，必要时用 tabs 看一眼"}
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        return {"exit": 2, "data": err, "text": json.dumps(err, ensure_ascii=False),
                "stderr": out[-800:]}
    text = (p.stdout or "").strip()
    data = None
    try:
        data = json.loads(text.splitlines()[-1]) if text else None
    except Exception:
        data = None
    if data is None and p.returncode != 0:
        data = {"ok": False, "error": (p.stderr or text or "no output").strip()[-600:]}
        text = json.dumps(data, ensure_ascii=False)
    return {"exit": p.returncode, "data": data, "text": text, "stderr": (p.stderr or "")[-600:]}


# ------------------------------------------------------------------ 参数 → argv

def _argv(args: dict, cmd: str, *rest) -> list:
    argv: list = [CLI]
    if args.get("endpoint"):
        argv += ["--endpoint", args["endpoint"]]
    argv += [cmd, *[str(x) for x in rest], "--owner", _owner_for(args)]
    return argv


def tool_doctor(args):
    return _run_cli(_argv(args, "doctor"), TOOL_TIMEOUT["doctor"])


def tool_launch(args):
    engine = (args.get("engine") or "edge").strip().lower()
    if engine not in LAUNCH:
        raise ValueError(f"engine 只能是 edge 或 chrome，收到 {engine}")
    return _run_cli([LAUNCH[engine], "launch"], TOOL_TIMEOUT["launch"],
                    env_extra={"BROWSER_ENGINE": engine})


def tool_tabs(args):
    return _run_cli(_argv(args, "tabs"), TOOL_TIMEOUT["tabs"])


def tool_nav(args):
    url = args.get("url")
    if not url:
        raise ValueError("url 必填")
    rest = [url]
    if args.get("tab"):
        rest += ["--tab", args["tab"]]
    if args.get("new"):
        rest.append("--new")
    if args.get("close_after"):
        rest.append("--close")
    return _run_cli(_argv(args, "nav", *rest), TOOL_TIMEOUT["nav"])


def tool_eval(args):
    expr, path = args.get("expression") or "", args.get("file")
    if not expr and not path:
        raise ValueError("expression 或 file 至少给一个")
    rest = ["--file", path] if path else [expr]
    if args.get("tab"):
        rest += ["--tab", args["tab"]]
    if args.get("new"):
        rest.append("--new")
    if args.get("close_after"):
        rest.append("--close")
    rest += ["--timeout", str(float(args.get("timeout") or 60))]
    return _run_cli(_argv(args, "eval", *rest), TOOL_TIMEOUT["eval"])


def tool_fetch(args):
    url = args.get("url")
    if not url:
        raise ValueError("url 必填")
    rest = [url]
    if args.get("out"):
        rest += ["--out", args["out"]]
    if args.get("nav"):
        rest += ["--nav", args["nav"]]
    if args.get("tab"):
        rest += ["--tab", args["tab"]]
    if args.get("new"):
        rest.append("--new")
    if args.get("close_after"):
        rest.append("--close")
    rest += ["--timeout", str(float(args.get("timeout") or 120))]
    return _run_cli(_argv(args, "fetch", *rest), TOOL_TIMEOUT["fetch"])


def tool_harvest(args):
    url, out_dir = args.get("url"), args.get("out_dir")
    if not url or not out_dir:
        raise ValueError("url 和 out_dir 都必填")
    want = int(args.get("max_bytes") or MAX_BYTES_CAP)
    capped = min(max(1, want), MAX_BYTES_CAP)  # 硬上限，别让调用方绕过
    rest = [url, "--out-dir", out_dir, "--max-bytes", str(capped)]
    if args.get("name"):
        rest += ["--name", args["name"]]
    if args.get("tab"):
        rest += ["--tab", args["tab"]]
    if args.get("new"):
        rest.append("--new")
    if args.get("close_after"):
        rest.append("--close")
    if args.get("settle"):
        rest += ["--settle", str(float(args["settle"]))]
    if args.get("timeout"):
        rest += ["--timeout", str(float(args["timeout"]))]
    out = _run_cli(_argv(args, "harvest", *rest), TOOL_TIMEOUT["harvest"])
    if capped != want:
        with contextlib.suppress(Exception):
            out["data"]["maxBytesCappedFrom"] = want
    return out


def tool_check(args):
    files = args.get("files") or []
    if not files:
        raise ValueError("files 必填（数组）")
    return _run_cli(_argv(args, "check", *files), TOOL_TIMEOUT["check"])


def tool_close(args):
    rest = ["--tab", args["tab"]] if args.get("tab") else []
    return _run_cli(_argv(args, "close", *rest), TOOL_TIMEOUT["close"])


def tool_quit(args):
    return _run_cli(_argv(args, "quit"), TOOL_TIMEOUT["quit"])


TOOLS = [
    ("doctor", "探活：CDP 端口是否在跑、代理 17890 是否监听、Google 是直连还是走代理。"
               "只读，不打开任何页面。",
     {"type": "object", "properties": {"endpoint": {"type": "string", "description": "CDP 端点，默认 http://127.0.0.1:9225"}}},
     tool_doctor),
    ("launch", "启动受控调试浏览器（独立 profile，会弹出一个浏览器窗口）。已在跑时复用。"
               "有副作用，先问过用户再用。",
     {"type": "object", "properties": {
         "engine": {"type": "string", "enum": ["edge", "chrome"], "description": "默认 edge"}}},
     tool_launch),
    ("tabs", "列当前所有标签页，标出每个页归属哪个 agent（owner）以及是不是你自己的工作页。",
     {"type": "object", "properties": {"owner": {"type": "string"}}},
     tool_tabs),
    ("nav", "导航到你自己的标签页（默认复用，没有才新开）。不会顶掉别的 agent 的页。",
     {"type": "object", "properties": {
         "url": {"type": "string"},
         "new": {"type": "boolean", "description": "强制新开一个标签"},
         "close_after": {"type": "boolean", "description": "干完关掉这个标签（会把工作页还原成原来那页）"},
         "tab": {"type": "string", "description": "指定 targetId（显式指定即接管归属）"},
         "owner": {"type": "string"}},
      "required": ["url"]},
     tool_nav),
    ("eval", "在你自己的标签页里执行 JS 并返回结果（awaitPromise）。读 DOM、点按钮、填表都靠它。"
             "JS 抛异常时返回 isError=true、error=javascript_exception。",
     {"type": "object", "properties": {
         "expression": {"type": "string"},
         "file": {"type": "string", "description": "从文件读 JS（大段脚本用）"},
         "tab": {"type": "string"},
         "new": {"type": "boolean"},
         "close_after": {"type": "boolean"},
         "timeout": {"type": "number"},
         "owner": {"type": "string"}}},
     tool_eval),
    ("fetch", "在页面上下文里 fetch（同源、带 cookie）取字节，目前只收 PDF。",
     {"type": "object", "properties": {
         "url": {"type": "string"},
         "out": {"type": "string", "description": "保存路径"},
         "nav": {"type": "string", "description": "先导航到这个落地页再 fetch"},
         "tab": {"type": "string"}, "new": {"type": "boolean"},
         "close_after": {"type": "boolean"}, "timeout": {"type": "number"},
         "owner": {"type": "string"}},
      "required": ["url"]},
     tool_fetch),
    ("harvest", "真导航 + 浏览器原生下载，暂存→校验（魔数/sha256/体积闸）→原子交付到 out_dir。"
                "max_bytes 硬上限 64 MB。",
     {"type": "object", "properties": {
         "url": {"type": "string"},
         "out_dir": {"type": "string"},
         "name": {"type": "string", "description": "另存文件名（只取末段，非法字符会被剥掉）"},
         "max_bytes": {"type": "integer", "description": "单文件上限，默认且最多 64 MB"},
         "tab": {"type": "string"}, "new": {"type": "boolean"},
         "close_after": {"type": "boolean"},
         "settle": {"type": "number", "description": "导航后等待秒数，默认 1.5"},
         "timeout": {"type": "number", "description": "等下载落盘的总秒数，默认 90"},
         "owner": {"type": "string"}},
      "required": ["url", "out_dir"]},
     tool_harvest),
    ("check", "校验已落盘文件：PDF 头 / %%EOF / 大小 / md5。",
     {"type": "object", "properties": {
         "files": {"type": "array", "items": {"type": "string"}}},
      "required": ["files"]},
     tool_check),
    ("close", "关掉你自己的标签页（不传 tab 就关工作页），并清掉归属记录。",
     {"type": "object", "properties": {"tab": {"type": "string"}, "owner": {"type": "string"}}},
     tool_close),
    ("quit", "优雅关掉整个调试浏览器实例。会关掉所有 agent 的页，非必要不用。",
     {"type": "object", "properties": {"owner": {"type": "string"}}},
     tool_quit),
]

TOOL_MAP = {name: fn for name, _desc, _schema, fn in TOOLS}


# ------------------------------------------------------------------ 协议

def _send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error(mid, code: int, message: str, data=None) -> None:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    _send({"jsonrpc": "2.0", "id": mid, "error": err})


def _result(mid, result: dict) -> None:
    _send({"jsonrpc": "2.0", "id": mid, "result": result})


def handle_initialize(mid, params: dict) -> None:
    client = (params.get("clientInfo") or {}).get("name") or ""
    STATE["client"] = client or None
    env_owner = (os.environ.get("BROWSER_OWNER") or "").strip()
    if env_owner:
        STATE["owner"] = env_owner
    elif client:
        STATE["owner"] = client
    requested = params.get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
    _result(mid, {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": (
            "受控调试浏览器（Edge/Chrome + CDP）。每个 agent 有自己名下的标签页，"
            "nav/eval/fetch/harvest 默认只用自己那页，不会顶掉别人。"
            "owner 优先级：工具参数 > 环境变量 BROWSER_OWNER > 客户端名；"
            "owner 只是协作标签，显式 tab 可接管别人的页。"
            f"当前 owner={STATE['owner'] or 'default'}。纯文本抓取不要用浏览器，用 web-search。"
        ),
    })


def handle_tools_list(mid, params: dict) -> None:
    tools = [{"name": name, "description": desc, "inputSchema": schema}
             for name, desc, schema, _fn in TOOLS]
    _result(mid, {"tools": tools})


def handle_tools_call(mid, params: dict) -> None:
    name = params.get("name")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        return _error(mid, -32602, "arguments 必须是对象")
    fn = TOOL_MAP.get(name)
    if not fn:
        return _error(mid, -32602, f"未知工具：{name}")
    started = time.time()
    try:
        out = fn(args)
    except Exception as e:
        return _result(mid, {"content": [{"type": "text", "text": json.dumps(
            {"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)}],
            "isError": True})
    data = out.get("data")
    ok = data["ok"] if isinstance(data, dict) and isinstance(data.get("ok"), bool) else (out.get("exit") == 0)
    if isinstance(data, dict):
        data.setdefault("tookSeconds", round(time.time() - started, 2))
        if STATE["owner"]:
            data.setdefault("serverOwner", STATE["owner"])
        text = json.dumps(data, ensure_ascii=False)
    else:
        text = out.get("text") or json.dumps({"ok": ok}, ensure_ascii=False)
    if len(text) > 200_000:
        text = text[:200_000] + f"\n…（截断，原长 {len(text)} 字符）"
    _result(mid, {"content": [{"type": "text", "text": text}], "isError": not ok})


def handle(msg: dict) -> None:
    mid = msg.get("id")
    method = msg.get("method") or ""
    params = msg.get("params") or {}
    if "id" not in msg:  # 通知：一律不回
        return
    if method == "initialize":
        return handle_initialize(mid, params)
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return handle_tools_list(mid, params)
    if method == "tools/call":
        return handle_tools_call(mid, params)
    if method == "resources/list":
        return _result(mid, {"resources": []})
    if method == "prompts/list":
        return _result(mid, {"prompts": []})
    if method == "resources/templates/list":
        return _result(mid, {"resourceTemplates": []})
    _error(mid, -32601, f"Method not found: {method}")


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")
    log(f"{SERVER_NAME} {SERVER_VERSION} up; cli={CLI}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as e:
            _error(None, -32700, f"Parse error: {e}")
            continue
        if not isinstance(msg, dict):
            _error(None, -32600, "Invalid Request")
            continue
        try:
            handle(msg)
        except Exception as e:  # 兜底：单条坏了不许带崩整个进程
            log("unhandled:", repr(e))
            if "id" in msg:
                _error(msg.get("id"), -32603, f"Internal error: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
