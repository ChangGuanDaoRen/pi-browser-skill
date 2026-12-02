#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""browser_cdp — 零外部框架的 CDP 小工具（只依赖 websocket-client）。

为什么不用 Playwright：本机沙箱禁命名管道，Playwright 起子进程直接
`PermissionError: [WinError 5]`；而裸 WebSocket + Runtime.evaluate 足够干完
「导航 / 读页面 / 页面内取字节 / 浏览器原生下载」这四件事。

前置：一个带 --remote-debugging-port 的 Chrome/Edge。当前自包含实例由
本目录的 `启动调试浏览器-Edge.vbs`（9225）或 `启动调试浏览器-Chrome.vbs`（9235）启动；
旧 9223 套件已退役，`--endpoint` 仍可指向任意调试端口；
Chrome 136 起默认 user-data-dir 不允许开调试端口，所以实例必须是非默认 profile。

用法（全部命令失败时 exit 2，成功 exit 0）：
  browser_cdp.py doctor                          # 探活：CDP / 代理端口 / 直连外网
  browser_cdp.py tabs                            # 列目标页
  browser_cdp.py nav <url>                       # 复用工作页导航（没有才新开）
  browser_cdp.py nav <url> --tab <targetId>      # 指定标签
  browser_cdp.py nav <url> --new                 # 强制新开一个标签
  browser_cdp.py nav <url> --close               # 干完关掉工作页
  browser_cdp.py eval <expr> [--tab <id>]        # 页面内求值（awaitPromise）
  browser_cdp.py eval --file a.js [--tab <id>]
  browser_cdp.py fetch <url> --out a.pdf [--tab <id>]     # 页面内 fetch 取字节
  browser_cdp.py harvest <url> --out-dir <dir> [--name a.pdf] [--tab <id>]
                                                 # 先设下载目录再真导航（必要时 <a download>）
  browser_cdp.py check <file> [...]              # 校验已落盘文件（魔数 / sha256）
  browser_cdp.py close [--tab <id>]              # 关掉工作页并清掉记住的 id
  browser_cdp.py quit                            # 优雅关掉整个调试浏览器

全局开关：`--owner <名字>`（默认取环境变量 BROWSER_OWNER，再没有就是 default）。
所有子命令都认它，`browser_owner.py` 负责按 owner 分管状态。

标签页策略（多 agent 共用同一个浏览器）：
  1) 先复用**自己名下**记住的工作页；
  2) 自己的页没了，就挑一个**没被任何 owner 认领**的页；
  3) 都没有才新建。
别的 owner 的页不会被顶掉，除非显式 `--tab <id>`（显式指定即接管归属）。
**从不无节制开新标签。** 同名 owner 的并发调用照旧排队，靠端点锁隔离。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import uuid
import urllib.request

import browser_owner as _owner

DEFAULT_ENDPOINT = "http://127.0.0.1:9225"
PROXY_PORT = 17890  # browser-go unified port (was 7890 in the legacy suite)

# Windows 控制台默认 cp936，被 dsh 以 UTF-8 解码会乱码；统一改成 UTF-8 输出
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 基础工具

def _json_out(rec: dict) -> None:
    print(json.dumps(rec, ensure_ascii=False), flush=True)


def _no_proxy_opener():
    # 本机 HTTP_PROXY 常被注入（曾见 127.0.0.1:6079），不清空会把本地请求也转给代理
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(endpoint: str, path: str, timeout: float = 6.0) -> dict:
    url = endpoint.rstrip("/") + path
    with _no_proxy_opener().open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def tcp_ok(host: str, port: int, timeout: float = 4.0) -> tuple[bool, str]:
    try:
        ip = socket.gethostbyname(host)
    except OSError as e:
        return False, f"dns fail: {e}"
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((ip, port))
        return True, ip
    except OSError as e:
        return False, f"{ip} {type(e).__name__}: {e}"
    finally:
        s.close()


def proxy_connect_ok(host: str, port: int, proxy_port: int = PROXY_PORT,
                     timeout: float = 8.0) -> tuple[bool, str]:
    """用 HTTP CONNECT 验证「代理能不能把流量带出去」，不下载任何正文。"""
    try:
        s = socket.create_connection(("127.0.0.1", proxy_port), timeout=timeout)
    except OSError as e:
        return False, f"proxy {proxy_port} unreachable: {e}"
    try:
        req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n"
        s.sendall(req.encode())
        buf = s.recv(64).decode("latin-1", "replace")
        if "200" in buf.split("\r\n")[0]:
            return True, buf.split("\r\n")[0].strip()
        return False, buf.split("\r\n")[0].strip() or "no response"
    except OSError as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        s.close()


# ---------------------------------------------------------------- CDP 客户端

class CDP:
    def __init__(self, ws_url: str, max_size: int = 512 * 1024 * 1024):
        import threading
        import websocket  # 延迟导入：没装时给出可读报错
        self.ws = websocket.create_connection(
            ws_url, timeout=30, suppress_origin=True, max_size=max_size)
        self.n = 0
        # 一个连接同一时刻只能有一个 call：send/recv 不是线程安全的，
        # 两个线程同时 recv 会把对方的响应读走。超时后整个连接作废。
        self._lock = threading.RLock()
        self.dead = None

    def call(self, method: str, params: dict | None = None,
             session: str | None = None, timeout: float = 90) -> dict:
        if self.dead:
            return {"__err__": f"connection abandoned: {self.dead}"}
        with self._lock:
            return self._call(method, params, session, timeout)

    def _call(self, method: str, params: dict | None,
              session: str | None, timeout: float) -> dict:
        self.n += 1
        mid = self.n
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        # CDP 消息里可能有孤立代理字符（页面文本常带 emoji 残片），
        # 先过一遍 ensure_ascii 转义再编码，否则 websocket 层 encode 会炸。
        self.ws.send(json.dumps(msg, ensure_ascii=True))
        import websocket
        end = time.time() + timeout
        while time.time() < end:
            try:
                self.ws.settimeout(min(3, max(0.4, end - time.time())))
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not raw:
                continue
            d = json.loads(raw)
            if d.get("id") == mid:
                if "error" in d:
                    return {"__err__": d["error"]}
                return d.get("result", {})
        # 超时：流里还挂着这条的响应，继续复用会把下一次 recv 读到它。
        # 直接作废连接（上层会关掉）；下一个调用重新开连接。
        self.dead = f"timeout {method}"
        with contextlib.suppress(Exception):
            self.ws.close()
        return {"__err__": f"timeout {method}"}

    def js(self, sid: str, expr: str, timeout: float = 60):
        r = self.call("Runtime.evaluate",
                      {"expression": expr, "awaitPromise": True, "returnByValue": True},
                      sid, timeout)
        if "__err__" in r:
            return None
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _owner_arg(args) -> str:
    return _owner.normalize_owner(getattr(args, "owner", None) or _owner.current_owner())


def _page_op_lock(endpoint: str, target_id: str | None, timeout: float = 180.0):
    """同一个页上的完整操作串行化：导航/求值/取字节期间不许别人插进来。"""
    return _owner.op_lock(endpoint, "page-" + (target_id or "none"), timeout=timeout)


def open_session(endpoint: str, target_id: str | None, create: bool,
                 owner: str | None = None):
    """返回 (cdp, session_id, target_id, created, owner)。

    target_id 为空时按这个顺序选页：自己名下的工作页 -> 没人认领的页 -> 新建。
    create=True 才强制新建（--new）。显式给 target_id 则直接接管归属。
    """
    owner = _owner.normalize_owner(owner or _owner.current_owner())
    prev_remembered = _owner.read_worktab(endpoint, owner)
    with _owner.endpoint_lock(endpoint):
        ver = http_json(endpoint, "/json/version")
        cdp = CDP(ver["webSocketDebuggerUrl"])
        created = False
        if not target_id:
            pages = [t for t in http_json(endpoint, "/json/list") if t.get("type") == "page"]
            ids = {t["id"] for t in pages}
            claimed = set(_owner.list_owners(endpoint).values())
            remembered = _owner.read_worktab(endpoint, owner)
            if create:
                target_id = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
                created = True
            elif remembered in ids:
                target_id = remembered
            else:
                free = [t["id"] for t in pages if t["id"] not in claimed]
                if free:
                    target_id = free[0]
                else:
                    target_id = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
                    created = True
        att = cdp.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        if "__err__" in att or "sessionId" not in att:
            cdp.close()
            raise RuntimeError(f"attach failed for {target_id}: {att.get('__err__') or att}"
                               "（targetId 已失效或不是当前浏览器的页）")
        sid = att["sessionId"]
        cdp.call("Page.enable", {}, sid)
        cdp.call("Runtime.enable", {}, sid)
        _owner.write_worktab(endpoint, target_id, owner)
        # --new 造的是临时页：记一下原来那一页，--close 时还原，
        # 免得「开临时页取一次东西」把 owner 自己的工作页记录冲掉。
        cdp.prev_worktab = prev_remembered if created and prev_remembered != target_id else None
    return cdp, sid, target_id, created, owner


def close_session(cdp: CDP, target_id: str, close_tab: bool = False,
                  endpoint: str | None = None, owner: str | None = None) -> None:
    """close_tab=True 才真关页（`--close`）；否则留着给下一条命令复用。"""
    if close_tab and target_id:
        try:
            cdp.call("Target.closeTarget", {"targetId": target_id}, timeout=10)
        except Exception:
            pass
        if endpoint:
            prev = getattr(cdp, "prev_worktab", None)
            if prev:
                _owner.write_worktab(endpoint, prev, owner)
            elif _owner.read_worktab(endpoint, owner) == target_id:
                _owner.write_worktab(endpoint, None, owner)
    cdp.close()


def wait_ready(cdp: CDP, sid: str, timeout: float = 45) -> str:
    end = time.time() + timeout
    while time.time() < end:
        v = cdp.js(sid, "document.readyState", timeout=8)
        if v in ("interactive", "complete"):
            return v
        time.sleep(0.5)
    return "timeout"


# ---------------------------------------------------------------- 子命令

def cmd_doctor(args) -> int:
    rec = {"endpoint": args.endpoint}
    try:
        ver = http_json(args.endpoint, "/json/version", timeout=5)
        rec["cdp"] = "up"
        rec["browser"] = ver.get("Browser")
        try:
            pages = [t for t in http_json(args.endpoint, "/json/list") if t.get("type") == "page"]
            rec["pages"] = len(pages)
        except Exception:
            rec["pages"] = None
    except Exception as e:
        rec["cdp"] = "down"
        rec["cdp_err"] = f"{type(e).__name__}: {e}"
    okpx, infopx = tcp_ok("127.0.0.1", PROXY_PORT, timeout=2)
    rec["proxy_port"] = PROXY_PORT
    rec["proxy_listening"] = "listening" if okpx else "closed"
    if not okpx:
        rec["proxy_note"] = f"{infopx}; foreign sites fall back to DIRECT"
    ok_direct, d_direct = tcp_ok("www.baidu.com", 443)
    rec["domestic_direct"] = ok_direct
    if not ok_direct:
        rec["domestic_err"] = d_direct
    ok_g, g_info = tcp_ok("www.google.com", 443, timeout=4)
    rec["google_direct"] = ok_g
    if not ok_g:
        rec["google_note"] = g_info
    if okpx:
        okp, p_info = proxy_connect_ok("www.google.com", 443)
        rec["google_via_proxy"] = okp
        rec["proxy_handshake"] = p_info
    # PAC/代理不可用只是降级：CDP 起来了就算成功，别把「起得来但外网不好走」
    # 和「根本没起来」混成同一个失败码（launch 会把这里的返回值直接透出去）。
    rec["degraded"] = rec.get("proxy_listening") != "listening"
    _json_out(rec)
    return 0 if rec.get("cdp") == "up" else 2


def cmd_tabs(args) -> int:
    pages = http_json(args.endpoint, "/json/list")
    me = _owner_arg(args)
    owners = _owner.list_owners(args.endpoint)
    by_target = {tid: who for who, tid in owners.items()}
    work = _owner.read_worktab(args.endpoint, me)
    out = [{"id": t.get("id"), "type": t.get("type"), "title": (t.get("title") or "")[:80],
            "url": (t.get("url") or "")[:160], "owner": by_target.get(t.get("id")),
            "work": t.get("id") == work}
           for t in pages]
    _json_out({"count": len(out), "owner": me, "work": work, "targets": out})
    return 0


def cmd_close(args) -> int:
    """关掉工作页（或 --tab 指定的页）并清掉记住的 id。"""
    me = _owner_arg(args)
    target = args.tab or _owner.read_worktab(args.endpoint, me)
    if not target:
        _json_out({"ok": True, "owner": me, "closed": None, "note": "没有记住的工作页"})
        return 0
    cdp, sid, tid, created, owner = open_session(args.endpoint, target, create=False, owner=me)
    try:
        with _page_op_lock(args.endpoint, tid):
            r = cdp.call("Target.closeTarget", {"targetId": tid}, timeout=10)
            if _owner.read_worktab(args.endpoint, owner) == tid:
                _owner.write_worktab(args.endpoint, None, owner)
            _json_out({"ok": "__err__" not in r, "owner": owner, "closed": tid})
            return 0 if "__err__" not in r else 2
    finally:
        cdp.close()


def cmd_quit(args) -> int:
    """优雅关掉整个调试浏览器（只开着的那个 CDP 实例，不动用户自己开的浏览器）。"""
    ver = http_json(args.endpoint, "/json/version", timeout=5)
    cdp = CDP(ver["webSocketDebuggerUrl"])
    try:
        r = cdp.call("Browser.close", {}, timeout=10)
    finally:
        cdp.close()
    # 等 CDP 端口真正关闭（最多 10s），避免紧接着的迁移/move 被文件锁拦住
    for _ in range(20):
        try:
            http_json(args.endpoint, "/json/version", timeout=1)
        except Exception:
            break
        time.sleep(0.5)
    _json_out({"ok": "__err__" not in r, "closed": "__err__" not in r,
               "endpoint": args.endpoint})
    return 0 if "__err__" not in r else 2


def cmd_nav(args) -> int:
    me = _owner_arg(args)
    cdp, sid, tid, created, owner = open_session(
        args.endpoint, args.tab, create=getattr(args, "new", False), owner=me)
    try:
        with _page_op_lock(args.endpoint, tid):
            return _nav_locked(args, cdp, sid, tid, created, owner)
    finally:
        close_session(cdp, tid, getattr(args, "close", False), args.endpoint, owner)


def _nav_locked(args, cdp, sid, tid, created, owner) -> int:
    nav = cdp.call("Page.navigate", {"url": args.url}, sid, timeout=70)
    nav_err = nav.get("__err__") or nav.get("errorText")
    state = wait_ready(cdp, sid) if not nav_err else "aborted"
    title = cdp.js(sid, "document.title") or ""
    href = cdp.js(sid, "location.href") or ""
    rec = {"ok": not nav_err, "owner": owner, "targetId": tid, "created": created,
           "readyState": state, "title": title[:120], "url": href[:200]}
    if nav.get("errorText"):  # 网络层失败时唯一可靠的原因（chrome-error:// 页读不到文本）
        rec["errorText"] = nav["errorText"]
    if nav.get("__err__"):    # 超时 / 协议错误：旧版会误判成成功
        rec["navigate_error"] = nav["__err__"]
    if nav_err:
        rec["error"] = nav_err
    _json_out(rec)
    return 0 if rec["ok"] else 2


def cmd_eval(args) -> int:
    expr = args.expr
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            expr = f.read()
    if not expr:
        _json_out({"ok": False, "error": "empty expression"})
        return 2
    cdp, sid, tid, created, owner = open_session(
        args.endpoint, args.tab, create=getattr(args, "new", False), owner=_owner_arg(args))
    try:
        with _page_op_lock(args.endpoint, tid):
            r = cdp.call("Runtime.evaluate",
                         {"expression": expr, "awaitPromise": True, "returnByValue": True},
                         sid, timeout=args.timeout)
            if "__err__" in r:
                _json_out({"ok": False, "owner": owner, "error": r["__err__"]})
                return 2
            if r.get("exceptionDetails"):
                # JS 自己的异常走 exceptionDetails，不是协议 error：
                # 以前会被当成 ok:true，agent 会以为操作成功
                det = r["exceptionDetails"]
                exc = det.get("exception") or {}
                _json_out({"ok": False, "owner": owner, "targetId": tid,
                           "error": "javascript_exception",
                           "message": exc.get("description") or det.get("text"),
                           "line": det.get("lineNumber"), "column": det.get("columnNumber")})
                return 2
            res = r.get("result", {})
            _json_out({"ok": True, "owner": owner, "targetId": tid, "type": res.get("type"),
                       "value": res.get("value"), "description": res.get("description")})
            return 0
    finally:
        close_session(cdp, tid, getattr(args, "close", False), args.endpoint, owner)


FETCH_JS = r"""
(async () => {
  try {
    const r = await fetch(URL_ARG, {credentials: 'include'});
    const ct = r.headers.get('content-type') || '';
    const ab = await r.arrayBuffer();
    const u = new Uint8Array(ab);
    let bin = '';
    for (let i = 0; i < u.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000));
    }
    return JSON.stringify({s: r.status, ct: ct, n: u.length, b64: btoa(bin)});
  } catch (e) { return JSON.stringify({err: String(e)}); }
})()
"""


def cmd_fetch(args) -> int:
    cdp, sid, tid, created, owner = open_session(
        args.endpoint, args.tab, create=getattr(args, "new", False), owner=_owner_arg(args))
    try:
        with _page_op_lock(args.endpoint, tid):
            if args.nav:
                cdp.call("Page.navigate", {"url": args.nav}, sid, timeout=70)
                wait_ready(cdp, sid)
            expr = FETCH_JS.replace("URL_ARG", json.dumps(args.url))
            v = cdp.js(sid, expr, timeout=args.timeout)
            try:
                d = json.loads(v or "{}")
            except Exception:
                d = {"err": f"bad json: {str(v)[:120]}"}
            if d.get("err"):
                _json_out({"ok": False, "owner": owner, "error": d["err"]})
                return 2
            data = base64.b64decode(d.get("b64") or "")
            meta = {"ok": True, "owner": owner, "targetId": tid, "http_status": d.get("s"),
                    "content_type": d.get("ct"), "bytes": len(data)}
            if data[:4] != b"%PDF":
                meta["ok"] = False
                meta["error"] = "not_pdf"
                meta["head_hex"] = data[:16].hex()
                _json_out(meta)
                return 2
            out = args.out or os.path.join(os.getcwd(), "fetched.pdf")
            os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
            with open(out, "wb") as f:
                f.write(data)
            meta["saved"] = os.path.abspath(out)
            meta["md5"] = hashlib.md5(data).hexdigest()
            _json_out(meta)
            return 0
    finally:
        close_session(cdp, tid, getattr(args, "close", False), args.endpoint, owner)


ILLEGAL_NAME_CHARS = '<>:"|?*'
MAGIC = [
    (b"%PDF-", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
    (b"RIFF", "riff"),
    (b"PK\x03\x04", "zip"),
    (b"\x1f\x8b", "gzip"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"MZ", "exe"),
]


def sanitize_name(name: str, fallback: str = "download") -> str:
    """只当文件名用：取最后一段、剥 Windows 非法字符与控制字符、去首尾点、限长 120。

    `C:\\Windows\\evil.pdf` 和 `..\\..\\evil.pdf` 都只会剩下 `evil.pdf`，
    空名 / `.` / `..` 退回 fallback。
    """
    if not name:
        return fallback
    base = str(name).replace("\\", "/").split("/")[-1]
    base = "".join(ch for ch in base if ord(ch) >= 32 and ch not in ILLEGAL_NAME_CHARS)
    base = base.strip().strip(".")
    if base in ("", ".", ".."):
        return fallback
    stem, dot, ext = base.rpartition(".")
    if dot and 0 < len(ext) <= 10:
        base = stem[:110].rstrip(". ") + "." + ext
    else:
        base = base[:120].rstrip(". ")
    return base or fallback


def read_head(path: str, want: int = 4096) -> bytes:
    """只读文件头 want 字节，绝不整读。"""
    with open(path, "rb") as f:
        return f.read(want)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_type(head: bytes) -> str:
    for sig, name in MAGIC:
        if head.startswith(sig):
            return name
    if head[:512].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        return "html"
    return "unknown"


def validate_file(path: str, max_bytes: int = 64 << 20) -> dict:
    """落盘后校验：大小、头 4096 字节魔数、流式 sha256。不整读文件。"""
    size = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    rec = {"file": path, "bytes": size, "ext": ext, "maxBytes": max_bytes}
    if size == 0:
        rec.update({"ok": False, "error": "empty_file"})
        return rec
    if size > max_bytes:
        rec.update({"ok": False, "error": "E_DOWNLOAD_TOO_LARGE", "sha256": None})
        return rec
    head = read_head(path, 4096)
    kind = detect_type(head)
    rec.update({
        "ok": kind not in ("unknown", "html"),
        "type": kind,
        "typeMatchesExt": kind == ext or (kind == "jpeg" and ext in ("jpg", "jpeg")),
        "headBytesRead": len(head),
        "headHex": head[:16].hex(),
        "sha256": sha256_file(path),
    })
    if kind == "html":
        rec["error"] = "html_content（多为风控页/中间页，不是目标文件）"
    elif kind == "unknown":
        rec["error"] = "unknown_magic"
    return rec


def _snap(d: str) -> dict:
    """out_dir 快照：文件名 -> (size, mtime_ns)。

    下载落地有两种形态：新文件，或 Chrome 直接覆盖同名文件（mtime/size 变）。
    只看「有没有新名字」会把后者误判成 download_not_observed。
    """
    out = {}
    for f in os.listdir(d):
        try:
            st = os.stat(os.path.join(d, f))
            out[f] = (st.st_size, st.st_mtime_ns)
        except OSError:
            pass
    return out


def _deliver(src: str, out_dir: str, name: str) -> tuple[str, bool]:
    """同卷 os.replace 原子交付；跨卷先复制到同目录 .pi-part-* 再 rename。

    目标名已存在时不覆盖：保留浏览器给的原名（与旧行为一致）。
    """
    dst = os.path.join(out_dir, name)
    if os.path.exists(dst):
        dst = os.path.join(out_dir, os.path.basename(src))
        if os.path.exists(dst):
            raise FileExistsError(f"目标已存在：{dst}")
    try:
        os.replace(src, dst)
        return dst, True
    except OSError:
        part = os.path.join(out_dir, ".pi-part-" + uuid.uuid4().hex)
        try:
            shutil.copyfile(src, part)
            if os.path.getsize(part) != os.path.getsize(src):
                raise OSError("copy_size_mismatch")
            os.replace(part, dst)
        except BaseException:
            for p in (part, dst):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            raise
        return dst, True


def _stash_bytes(d: str) -> int:
    total = 0
    for f in os.listdir(d):
        try:
            total += os.path.getsize(os.path.join(d, f))
        except OSError:
            pass
    return total


def cmd_harvest(args) -> int:
    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    max_bytes = max(0, int(args.max_bytes))
    # 默认名跟着 URL 的扩展名走：以前一律补 .pdf，下载 .zip/.docx 会变成 x.zip.pdf。
    # 认不出扩展名时留空，让交付时用浏览器给的原名。
    _path = args.url.split("?")[0].split("#")[0]
    _ext = os.path.splitext(_path)[1].lower()
    if not re.fullmatch(r"\.[0-9a-z]{1,10}", _ext):
        _ext = ""
    default_name = (re.sub(r"[^0-9A-Za-z._-]+", "_", _path)[-60:] or "download") + _ext
    name = sanitize_name(args.name, default_name) if args.name else default_name
    stash = tempfile.mkdtemp(prefix="pi-cdp-stash-")
    cdp = sid = tid = created = owner = None
    try:
        cdp, sid, tid, created, owner = open_session(
            args.endpoint, args.tab, create=getattr(args, "new", False), owner=_owner_arg(args))
        with contextlib.ExitStack() as _locks:
            # 页面锁：同一个页上不许别的调用插进来；
            # 下载锁：Browser.setDownloadBehavior 是浏览器级全局设置，跨 owner 也要串行。
            _locks.enter_context(_page_op_lock(args.endpoint, tid))
            _locks.enter_context(_owner.op_lock(args.endpoint, "download",
                                                timeout=args.timeout + 120))
            return _harvest_locked(args, cdp, sid, tid, owner, stash, out_dir, max_bytes, name)
    finally:
        try:
            if cdp is not None:
                cdp.call("Browser.setDownloadBehavior", {"behavior": "default"})
        except Exception:
            pass
        shutil.rmtree(stash, ignore_errors=True)
        if cdp is not None:
            close_session(cdp, tid, getattr(args, "close", False), args.endpoint, owner)


def _harvest_locked(args, cdp, sid, tid, owner, stash, out_dir, max_bytes, name) -> int:
    # 顺序是硬的：必须在任何会触发下载的动作之前设好下载目录。
    # 直链 PDF 的 Page.navigate 会立刻返回 isDownload=True 并落盘，
    # 若先导航再 setDownloadBehavior，文件已进默认 Downloads，
    # out_dir 永远等不到新文件（2026-11-09 Chrome/Edge 156 实测）。
    # 下载先进私有暂存目录，校验通过才搬进 out_dir（不写半成品）。
    before = {}
    r = cdp.call("Browser.setDownloadBehavior",
                 {"behavior": "allow", "downloadPath": stash, "eventsEnabled": True})
    if "__err__" in r:
        _json_out({"ok": False, "error": r["__err__"]})
        return 2
    nav = cdp.call("Page.navigate", {"url": args.url}, sid, timeout=70)
    nav_err = nav.get("__err__") or nav.get("errorText")
    if nav_err and not nav.get("isDownload"):
        # 导航都没成，旧页面上的 <a download> 只会把当前页再下一次
        _json_out({"ok": False, "owner": owner, "targetId": tid, "error": "nav_failed",
                   "detail": nav_err, "out_dir": out_dir, "delivered": None})
        return 2
    state = wait_ready(cdp, sid)
    time.sleep(args.settle)
    # 直链附件：上一步已下载完（isDownload=True）；内联 PDF / 中间页
    # （isDownload=False）再用页面内 <a download> 强制原生下载。
    if not nav.get("isDownload"):
        js = ("(()=>{const a=document.createElement('a');a.href=location.href;"
              "a.download=%s;document.body.appendChild(a);a.click();return location.href;})()"
              % json.dumps(name))
        cdp.js(sid, js, timeout=20)
    url_base = os.path.basename(args.url.split("?")[0]) or ""
    prefer = [x for x in (name, url_base) if x]
    rec = {"owner": owner, "targetId": tid, "readyState": state,
           "navigate_isDownload": bool(nav.get("isDownload")),
           "out_dir": out_dir, "maxBytes": max_bytes,
           "staged": True, "atomic": False, "delivered": None}
    got = None
    end = time.time() + args.timeout
    while time.time() < end:
        cur = _snap(stash)
        total = sum(v[0] for v in cur.values())
        if max_bytes and total > max_bytes:
            for f in os.listdir(stash):
                try:
                    os.unlink(os.path.join(stash, f))
                except OSError:
                    pass
            rec.update({"ok": False, "error": "E_DOWNLOAD_TOO_LARGE",
                        "bytesSeen": total, "stagedCleaned": True})
            _json_out(rec)
            return 2
        ready = [f for f in cur
                 if not f.lower().endswith((".crdownload", ".tmp"))]
        if ready:
            cand = [f for f in prefer if f in ready]
            if not cand:
                pool = [f for f in ready if f.lower().endswith(
                    (".pdf", ".zip", ".bin", ".html", ".htm", ".doc", ".docx",
                     ".xls", ".xlsx", ".csv", ".txt"))] or ready
                cand = sorted(pool, key=lambda f: (-cur[f][0], f))
            got = os.path.join(stash, cand[0])
            # 等大小稳定：有的站点直接写正式名（没有 .crdownload），
            # 早一步校验会把半成品当成成品。
            prev = -1
            for _ in range(20):
                try:
                    cur_size = os.path.getsize(got)
                except OSError:
                    break
                if cur_size == prev:
                    break
                prev = cur_size
                time.sleep(0.15)
            break
        time.sleep(0.5)
    if not got:
        rec["error"] = "download_not_observed"
        _json_out(rec)
        return 2

    # 1) 校验（大小 / 魔数 / sha256），不通过就丢，绝不进 out_dir
    check = validate_file(got, max_bytes)
    rec.update({"type": check.get("type"), "typeMatchesExt": check.get("typeMatchesExt"),
                "sha256": check.get("sha256"), "headHex": check.get("headHex"),
                "headBytesRead": check.get("headBytesRead"), "bytes": check.get("bytes")})
    if not check.get("ok"):
        rec.update({"ok": False, "error": check.get("error"), "stagedCleaned": True})
        _json_out(rec)
        return 2

    # 2) 交付：同卷 rename，失败走 .pi-part + rename
    try:
        delivered, atomic = _deliver(got, out_dir, name)
    except Exception as e:
        rec.update({"ok": False, "error": f"deliver_failed: {type(e).__name__}: {e}",
                    "stagedCleaned": True})
        _json_out(rec)
        return 2
    rec.update({"ok": True, "file": delivered, "delivered": delivered,
                "atomic": atomic, "pdf": check.get("type") == "pdf"})
    if os.path.basename(delivered) != name:
        rec["name_note"] = "kept original name: target existed before delivery"
    _json_out(rec)
    return 0


def cmd_check(args) -> int:
    rows = []
    bad = 0
    for p in args.files:
        rec = {"file": os.path.abspath(p)}
        if not os.path.exists(p):
            rec.update({"ok": False, "error": "missing"})
            bad += 1
            rows.append(rec)
            continue
        size = os.path.getsize(p)
        h = hashlib.md5()
        with open(p, "rb") as f:
            head = f.read(4)
            f.seek(max(0, size - 2048))
            tail = f.read()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        ok = head == b"%PDF" and b"%%EOF" in tail and size > 1024
        rec.update({"ok": ok, "bytes": size, "pdf_head": head == b"%PDF",
                    "eof_marker": b"%%EOF" in tail, "md5": h.hexdigest()})
        if not ok:
            bad += 1
        rows.append(rec)
    _json_out({"count": len(rows), "bad": bad, "rows": rows})
    return 0 if bad == 0 else 2


# ---------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="零外部框架的 CDP 小工具（依赖 websocket-client）")
    ap.add_argument("--endpoint", default=os.environ.get("BROWSER_CDP", DEFAULT_ENDPOINT),
                    help=f"CDP HTTP 端点，默认 {DEFAULT_ENDPOINT}")
    # --owner 统一挂在每个子命令上（MCP 层直接构造 Namespace，也走同一个值）
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--owner", default=None,
                        help="标签页归属（多 agent 隔离用），默认取 BROWSER_OWNER 或 default")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", parents=[common],
                   help="探活：CDP / 17890 / 直连").set_defaults(func=cmd_doctor)

    sub.add_parser("tabs", parents=[common], help="列目标页（带 owner）").set_defaults(func=cmd_tabs)

    sub.add_parser("quit", parents=[common],
                   help="优雅关掉整个调试浏览器").set_defaults(func=cmd_quit)

    p = sub.add_parser("nav", parents=[common], help="导航（默认复用自己名下页，没有才新开）")
    p.add_argument("url")
    p.add_argument("--tab", help="指定 targetId（显式指定即接管归属）")
    p.add_argument("--new", action="store_true", help="强制新开一个标签")
    p.add_argument("--close", action="store_true", help="干完关掉这个标签")
    p.set_defaults(func=cmd_nav)

    p = sub.add_parser("eval", parents=[common], help="页面内求值")
    p.add_argument("expr", nargs="?", default="")
    p.add_argument("--file", help="从文件读 JS")
    p.add_argument("--tab")
    p.add_argument("--new", action="store_true", help="强制新开一个标签")
    p.add_argument("--close", action="store_true", help="干完关掉这个标签")
    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("fetch", parents=[common], help="页面内 fetch 取字节（同源、带 cookie）")
    p.add_argument("url")
    p.add_argument("--out", help="保存路径（.pdf）")
    p.add_argument("--nav", help="先导航到这个落地页，再发起 fetch")
    p.add_argument("--tab")
    p.add_argument("--new", action="store_true", help="强制新开一个标签")
    p.add_argument("--close", action="store_true", help="干完关掉这个标签")
    p.add_argument("--timeout", type=float, default=120)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("harvest", parents=[common],
                       help="真导航 + <a download> 浏览器原生下载（暂存→校验→原子交付）")
    p.add_argument("url")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--name")
    p.add_argument("--max-bytes", type=int, default=64 << 20,
                   help="单文件上限，默认 64 MB，只能往小调")
    p.add_argument("--tab")
    p.add_argument("--new", action="store_true", help="强制新开一个标签")
    p.add_argument("--close", action="store_true", help="干完关掉这个标签")
    p.add_argument("--settle", type=float, default=1.5, help="导航完成后等待秒数")
    p.add_argument("--timeout", type=float, default=90, help="等下载落盘的总秒数")
    p.set_defaults(func=cmd_harvest)

    p = sub.add_parser("close", parents=[common], help="关掉自己的工作页（清掉记住的 targetId）")
    p.add_argument("--tab", help="指定要关的 targetId，默认关自己的工作页")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("check", parents=[common], help="校验已落盘 PDF")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_check)

    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ImportError as e:
        _json_out({"ok": False, "error": f"缺依赖：{e}；装 websocket-client 或用本机 python 运行"})
        return 2
    except Exception as e:  # 网络/协议错误统一收敛成 exit 2，方便上层判分支
        _json_out({"ok": False, "error": f"{type(e).__name__}: {e}"})
        return 2


if __name__ == "__main__":
    sys.exit(main())
