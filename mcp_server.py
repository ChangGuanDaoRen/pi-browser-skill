#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""mcp_server — agent-browser 的 MCP stdio 服务（多 agent 共用同一个调试浏览器）。

协议要点（MCP / JSON-RPC 2.0 over stdio），与 C:\\my\\memory\\engine\\src\\mcp-server.mjs 同款：
  · stdin 一行一个 JSON-RPC 消息，stdout 一行一个 JSON 响应，绝无其他输出；
  · 调试信息一律走 stderr；
  · 带 id 的请求必须回一条；通知（无 id）绝不回；
  · 坏 JSON → -32700；未知方法 → -32601；参数不合法 → -32602；
  · 任何内部异常都收敛成错误响应，进程不崩。

归属（owner）：
  · 默认取 initialize 时客户端自报的 clientInfo.name（pi 会报 "pi"），
    没有就取环境变量 BROWSER_OWNER，再没有就是 "default"；
  · 每个工具都可传 `owner` 覆盖，便于同一 agent 开多个独立标签域；
  · 状态在 %USERPROFILE%\\browser-state\\owners\\<端点>\\<owner>.json。

工具：doctor / launch / tabs / nav / eval / fetch / harvest / check / close / quit。
真正的实现在同目录的 browser_cdp.py（CLI 与 MCP 共用一份，不复制逻辑）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import browser_cdp as B  # noqa: E402
import browser_owner as O  # noqa: E402

SERVER_NAME = "agent-browser"
SERVER_VERSION = "1.0.0"
LATEST_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = [LATEST_PROTOCOL_VERSION, "2025-06-18", "2025-03-26", "2024-11-05"]

STATE = {"owner": None, "client": None, "initialized": False}

# 单个工具的最长执行秒数。harvest 要等浏览器下载，给足余量。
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


# ------------------------------------------------------------------ 参数骨架

def _ns(**kw):
    """browser_cdp 的 cmd_* 按 argparse Namespace 取值，这里补齐全字段。"""
    base = dict(endpoint=None, owner=None, tab=None, new=False, close=False,
                url=None, expr=None, file=None, timeout=None, out=None, nav=None,
                out_dir=None, name=None, max_bytes=None, settle=None, files=None)
    base.update(kw)
    return type("Args", (), base)()


def _endpoint(args: dict) -> str:
    return (args.get("endpoint") or os.environ.get("BROWSER_CDP")
            or B.DEFAULT_ENDPOINT).rstrip("/")


def _owner_for(args: dict) -> str:
    return O.normalize_owner(args.get("owner") or STATE["owner"] or O.current_owner())


def _run(fn, ns) -> dict:
    """跑一个 cmd_*：捕获它打到 stdout 的那行 JSON，返回 {ok, exit, data|text}。"""
    buf = io.StringIO()
    rc = 2
    with contextlib.redirect_stdout(buf):
        try:
            rc = fn(ns)
        except Exception as e:
            rc = 2
            buf = io.StringIO(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                                        ensure_ascii=False))
    text = buf.getvalue().strip()
    data = None
    try:
        data = json.loads(text)
    except Exception:
        data = None
    return {"exit": rc, "data": data, "text": text}


# ------------------------------------------------------------------ 各工具

def tool_doctor(args: dict) -> dict:
    ns = _ns(endpoint=_endpoint(args), owner=_owner_for(args))
    return _run(B.cmd_doctor, ns)


def tool_launch(args: dict) -> dict:
    """起调试浏览器。engine=edge|chrome；重复启动会复用已在跑的实例。"""
    engine = (args.get("engine") or "edge").strip().lower()
    if engine not in ("edge", "chrome"):
        return {"exit": 2, "data": {"ok": False, "error": f"engine 只能是 edge 或 chrome，收到 {engine}"},
                "text": ""}
    os.environ["BROWSER_ENGINE"] = engine
    for mod in ("debug_browser",):
        sys.modules.pop(mod, None)
    saved_argv = sys.argv
    saved_engine = os.environ.get("BROWSER_ENGINE")
    os.environ["BROWSER_ENGINE"] = engine
    sys.argv = [os.path.join(HERE, "debug_browser.py"), "launch"]
    buf = io.StringIO()
    try:
        import debug_browser as D  # 延迟导入：切引擎时重载
        with contextlib.redirect_stdout(buf):
            rc = D.main()
    except Exception as e:
        rc = 2
        buf.write(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
    finally:
        sys.argv = saved_argv
        if saved_engine is None:
            os.environ.pop("BROWSER_ENGINE", None)
        else:
            os.environ["BROWSER_ENGINE"] = saved_engine
    text = buf.getvalue().strip()
    data = None
    with contextlib.suppress(Exception):
        data = json.loads(text)
    return {"exit": rc, "data": data, "text": text}


def tool_tabs(args: dict) -> dict:
    return _run(B.cmd_tabs, _ns(endpoint=_endpoint(args), owner=_owner_for(args)))


def tool_nav(args: dict) -> dict:
    url = args.get("url")
    if not url:
        raise ValueError("url 必填")
    ns = _ns(endpoint=_endpoint(args), owner=_owner_for(args), url=url,
             tab=args.get("tab"), new=bool(args.get("new")),
             close=bool(args.get("close_after")))
    return _run(B.cmd_nav, ns)


def tool_eval(args: dict) -> dict:
    expr = args.get("expression") or ""
    path = args.get("file")
    if not expr and not path:
        raise ValueError("expression 或 file 至少给一个")
    ns = _ns(endpoint=_endpoint(args), owner=_owner_for(args), expr=expr, file=path,
             tab=args.get("tab"), new=bool(args.get("new")),
             close=bool(args.get("close_after")),
             timeout=float(args.get("timeout") or 60))
    return _run(B.cmd_eval, ns)


def tool_fetch(args: dict) -> dict:
    url = args.get("url")
    if not url:
        raise ValueError("url 必填")
    ns = _ns(endpoint=_endpoint(args), owner=_owner_for(args), url=url,
             out=args.get("out"), nav=args.get("nav"), tab=args.get("tab"),
             new=bool(args.get("new")), close=bool(args.get("close_after")),
             timeout=float(args.get("timeout") or 120))
    return _run(B.cmd_fetch, ns)


def tool_harvest(args: dict) -> dict:
    url, out_dir = args.get("url"), args.get("out_dir")
    if not url or not out_dir:
        raise ValueError("url 和 out_dir 都必填")
    ns = _ns(endpoint=_endpoint(args), owner=_owner_for(args), url=url, out_dir=out_dir,
             name=args.get("name"), max_bytes=int(args.get("max_bytes") or (64 << 20)),
             tab=args.get("tab"), new=bool(args.get("new")),
             close=bool(args.get("close_after")),
             settle=float(args.get("settle") or 1.5),
             timeout=float(args.get("timeout") or 90))
    return _run(B.cmd_harvest, ns)


def tool_check(args: dict) -> dict:
    files = args.get("files") or []
    if not files:
        raise ValueError("files 必填（数组）")
    return _run(B.cmd_check, _ns(endpoint=_endpoint(args), owner=_owner_for(args), files=files))


def tool_close(args: dict) -> dict:
    ns = _ns(endpoint=_endpoint(args), owner=_owner_for(args), tab=args.get("tab"))
    return _run(B.cmd_close, ns)


def tool_quit(args: dict) -> dict:
    """只关这个 CDP 实例（工具自己起的那个窗口），不动用户手动开的浏览器。"""
    return _run(B.cmd_quit, _ns(endpoint=_endpoint(args), owner=_owner_for(args)))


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
         "close_after": {"type": "boolean", "description": "干完关掉这个标签"},
         "tab": {"type": "string", "description": "指定 targetId（显式指定即接管归属）"},
         "owner": {"type": "string"}},
      "required": ["url"]},
     tool_nav),
    ("eval", "在你自己的标签页里执行 JS 并返回结果（awaitPromise）。读 DOM、点按钮、填表都靠它。",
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
    ("harvest", "真导航 + 浏览器原生下载，暂存→校验（魔数/sha256/体积闸）→原子交付到 out_dir。",
     {"type": "object", "properties": {
         "url": {"type": "string"},
         "out_dir": {"type": "string"},
         "name": {"type": "string", "description": "另存文件名（只取末段，非法字符会被剥掉）"},
         "max_bytes": {"type": "integer", "description": "单文件上限，默认 64MB，只能往小调"},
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


def _call_with_timeout(fn, args: dict, seconds: float) -> dict:
    box = {}

    def runner():
        try:
            box["out"] = fn(args)
        except Exception as e:
            box["out"] = {"exit": 2, "data": {"ok": False, "error": f"{type(e).__name__}: {e}"},
                          "text": json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                                             ensure_ascii=False)}

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(seconds)
    if "out" not in box:
        return {"exit": 2, "data": {"ok": False, "error": f"timeout after {seconds:.0f}s"},
                "text": json.dumps({"ok": False, "error": f"timeout after {seconds:.0f}s"},
                                   ensure_ascii=False)}
    return box["out"]


def handle_initialize(mid, params: dict) -> None:
    client = (params.get("clientInfo") or {}).get("name") or ""
    STATE["client"] = client or None
    if client:
        STATE["owner"] = O.normalize_owner(client)
    STATE["initialized"] = True
    requested = params.get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
    _result(mid, {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": (
            "受控调试浏览器（Edge/Chrome + CDP）。每个 agent 有自己名下的标签页，"
            "nav/eval/fetch/harvest 默认只用自己那页，不会顶掉别人。"
            f"当前 owner={STATE['owner'] or O.current_owner()}；"
            f"状态目录 {O.state_root()}。纯文本抓取不要用浏览器，用 web-search。"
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
    limit = float(os.environ.get("BROWSER_MCP_TIMEOUT") or TOOL_TIMEOUT.get(name, 90))
    started = time.time()
    out = _call_with_timeout(fn, args, limit)
    took = round(time.time() - started, 2)
    data = out.get("data")
    if isinstance(data, dict) and isinstance(data.get("ok"), bool):
        ok = data["ok"]
    else:
        ok = out.get("exit") == 0
    text = out.get("text") or json.dumps(data or {"ok": ok}, ensure_ascii=False)
    if isinstance(data, dict):
        data.setdefault("tookSeconds", took)
        if STATE["owner"]:
            data.setdefault("serverOwner", STATE["owner"])
        text = json.dumps(data, ensure_ascii=False)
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
    if method in ("resources/list", "prompts/list"):
        return _result(mid, {"resources": []} if method == "resources/list" else {"prompts": []})
    if method in ("resources/templates/list",):
        return _result(mid, {"resourceTemplates": []})
    _error(mid, -32601, f"Method not found: {method}")


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")
    log(f"{SERVER_NAME} {SERVER_VERSION} up; state={O.state_root()}")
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
