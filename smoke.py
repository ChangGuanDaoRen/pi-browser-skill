#!/usr/bin/env python3
"""smoke.py — browser skill 冒烟检查

静态检查不需要浏览器；行为检查在 CDP 不可用时打 SKIP，不算失败。
    python smoke.py
退出码：0 全过；1 有 FAIL；2 有 WARN/SKIP 但无 FAIL。

检查分组：
  A. 源码可编译
  B. 两个引擎的 config.json、PAC、启动器
  C. browser_cdp.py doctor
  D. 纯函数：文件名消毒 / 魔数 / 只读 4 KB / sha256 / 体积闸
  E. owner 归属：消毒 / 端点 slug / 工作页读写 / 端点锁与操作锁互斥
  F. MCP：握手、工具清单、doctor 调用、未知工具、协议纯净性
  G. 行为（需 CDP）：本地 HTTP 服务 + 暂存→校验→原子交付 + 超限中止
  H. 并发（需 CDP）：两个 owner 并行导航拿到不同的页
"""
from __future__ import annotations

import glob
import contextlib
import hashlib
import http.server
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

results: list[tuple[str, str]] = []  # (PASS|WARN|FAIL|SKIP, msg)


def add(level: str, msg: str) -> None:
    results.append((level, msg))


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def run_cdp(*args: str, timeout: float = 30) -> tuple[int, dict]:
    out = subprocess.run(
        [sys.executable, str(HERE / "browser_cdp.py"), *args],
        capture_output=True, text=True, timeout=timeout,
    )
    lines = [ln for ln in out.stdout.strip().splitlines() if ln.strip()]
    try:
        data = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        data = {"raw": out.stdout[-200:]}
    return out.returncode, data


# ---------------------------------------------------------------- 本地测试服务

PDF_BYTES = (b"%PDF-1.7\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
             b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
             b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
             b"trailer<</Root 1 0 R>>\n%%EOF\n")


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):  # 安静
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/small.pdf":
            body = PDF_BYTES
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/slow.bin":
            total = 8 * 1024 * 1024
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            chunk = b"\x00" * (64 * 1024)
            sent = 0
            try:
                while sent < total:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    sent += len(chunk)
                    import time
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif path == "/blocked.html":
            body = b"<!DOCTYPE html><html><body>blocked</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)


def serve() -> tuple[http.server.ThreadingHTTPServer, str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# ---------------------------------------------------------------- 检查

def check_compile() -> None:
    files = [
        HERE / "debug_browser.py",
        HERE / "browser_cdp.py",
        HERE / "browser_owner.py",
        HERE / "mcp_server.py",
        HERE / "smoke.py",
        HERE / "chrome" / "debug_browser.py",
    ]
    for extra in ("requirements.txt", "README.md", "SKILL.md", "LICENSE", "proxy.pac"):
        if not (HERE / extra).is_file():
            add("FAIL", f"缺少 {extra}")
    if (HERE / "requirements.txt").is_file():
        req = (HERE / "requirements.txt").read_text(encoding="utf-8").strip()
        add("PASS" if "websocket-client" in req else "FAIL", f"requirements.txt 声明依赖（{req}）")
    for extra in ("agent-control/service_ctl.py", "agent-control/daemon.py"):
        ep = HERE / extra
        if ep.is_file():
            files.append(ep)
    for p in files:
        if not p.is_file():
            add("FAIL", f"缺少 {p.relative_to(HERE)}")
            continue
        try:
            py_compile.compile(str(p), doraise=True)
            add("PASS", f"编译 {p.relative_to(HERE)}")
        except Exception as e:  # noqa: BLE001
            add("FAIL", f"编译 {p.relative_to(HERE)}: {e}")


def check_configs() -> None:
    for label, cfg_path in (("edge", HERE / "config.json"), ("chrome", HERE / "chrome" / "config.json")):
        try:
            cfg = read_json(cfg_path)
            exe = Path(str(cfg.get("browser_exe", "")))
            add("PASS" if exe.is_file() else "FAIL", f"{label} 浏览器存在: {exe}")
            for key in ("name", "cdp_port", "pac_port", "pac_url", "proxy_server"):
                add("PASS" if cfg.get(key) not in (None, "") else "FAIL", f"{label}.{key} = {cfg.get(key)}")
            add("PASS" if str(cfg.get("proxy_server", "")).endswith(":17890") else "WARN",
                f"{label}.proxy_server 指向统一端口: {cfg.get('proxy_server')}")
        except Exception as e:  # noqa: BLE001
            add("FAIL", f"读取 {cfg_path.relative_to(HERE)}: {e}")


def check_pac_and_launchers() -> None:
    try:
        body = (HERE / "proxy.pac").read_text(encoding="utf-8", errors="replace")
        add("PASS" if "FindProxyForURL" in body else "FAIL", "proxy.pac 含 FindProxyForURL")
        add("PASS" if "PROXY 127.0.0.1:17890" in body else "FAIL", "proxy.pac 指向 17890")
    except Exception as e:  # noqa: BLE001
        add("FAIL", f"读取 proxy.pac: {e}")

    for vbs in ("启动调试浏览器-Edge.vbs", "启动调试浏览器-Chrome.vbs"):
        p = HERE / vbs
        if not p.is_file():
            add("FAIL", f"缺少 {vbs}")
            continue
        non_ascii = sum(1 for b in p.read_bytes() if b > 127)
        add("PASS" if non_ascii == 0 else "FAIL", f"{vbs} 纯 ASCII（非 ASCII 字节 {non_ascii}）")


def check_doctor() -> dict:
    try:
        code, data = run_cdp("doctor")
        add("PASS" if "cdp" in data else "FAIL", f"doctor 返回 JSON（cdp={data.get('cdp')}）")
        add("PASS" if data.get("proxy_port") == 17890 else "WARN", f"doctor.proxy_port={data.get('proxy_port')}")
        return data
    except Exception as e:  # noqa: BLE001
        add("FAIL", f"doctor 运行失败: {e}")
        return {}


def check_pure() -> None:
    """纯函数：不碰浏览器，任何环境都能跑。"""
    import browser_cdp as B

    cases = {
        "C:\\Windows\\evil.pdf": "evil.pdf",
        "..\\..\\evil.pdf": "evil.pdf",
        "../../x/y.zip": "y.zip",
        "a:b|c?.txt": "abc.txt",
        "..": "download",
        ".": "download",
        "": "download",
    }
    bad = [f"{k!r}->{B.sanitize_name(k)!r}" for k, v in cases.items() if B.sanitize_name(k) != v]
    add("PASS" if not bad else "FAIL", f"文件名消毒 {len(cases)} 例" + ("" if not bad else f"：{bad}"))
    add("PASS" if len(B.sanitize_name("x" * 300 + ".pdf")) <= 120 else "FAIL", "超长名截到 120")

    d = tempfile.mkdtemp(prefix="smoke-pure-")
    try:
        pdf = os.path.join(d, "a.pdf")
        with open(pdf, "wb") as f:
            f.write(b"%PDF-1.7\n" + b"x" * 1000)
        r = B.validate_file(pdf)
        add("PASS" if r.get("ok") and r.get("type") == "pdf" else "FAIL", f"validate pdf: {r.get('type')}")

        big = os.path.join(d, "big.bin")
        with open(big, "wb") as f:
            f.write(b"\x00" * 5000)
        r = B.validate_file(big, 1024)
        add("PASS" if r.get("error") == "E_DOWNLOAD_TOO_LARGE" else "FAIL", "体积闸：超上限判 E_DOWNLOAD_TOO_LARGE")

        page = os.path.join(d, "b.pdf")
        with open(page, "w", encoding="utf-8") as f:
            f.write("<!DOCTYPE html><html>blocked</html>")
        add("PASS" if B.validate_file(page).get("type") == "html" else "FAIL", "魔数：HTML 判成 html 并拒绝")

        empty = os.path.join(d, "e.bin")
        open(empty, "wb").close()
        add("PASS" if B.validate_file(empty).get("error") == "empty_file" else "FAIL", "空文件判 empty_file")

        large = os.path.join(d, "head.bin")
        with open(large, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"y" * (1 << 20))
        r = B.validate_file(large)
        add("PASS" if r.get("headBytesRead") == 4096 else "FAIL",
            f"只读文件头 4096 字节（实读 {r.get('headBytesRead')}）")
        want = hashlib.sha256(open(large, "rb").read()).hexdigest()
        add("PASS" if r.get("sha256") == want else "FAIL", "sha256 与整文件摘要一致")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_harvest_fake() -> None:
    """用假 CDP 跑完 harvest 全流程，不需要浏览器。"""
    import argparse
    import contextlib
    import io
    import time

    import browser_cdp as B

    class FakeCDP:
        def __init__(self, payload: bytes, chunk: int = 256 * 1024, delay: float = 0.05, name: str = "dl.bin"):
            self.payload, self.chunk, self.delay, self.name = payload, chunk, delay, name
            self.target = None

        def call(self, method, params=None, sid=None, timeout=None):
            params = params or {}
            if method == "Browser.setDownloadBehavior":
                if params.get("downloadPath"):
                    self.target = params["downloadPath"]
                return {}
            if method == "Page.navigate":
                threading.Thread(target=self._emit, daemon=True).start()
                return {"isDownload": True}
            return {}

        def js(self, sid, expr, timeout=None):
            return "complete"

        def close(self):
            pass

        def _emit(self):
            path = os.path.join(self.target, self.name)
            with open(path, "wb") as f:
                for i in range(0, len(self.payload), self.chunk):
                    f.write(self.payload[i:i + self.chunk])
                    f.flush()
                    time.sleep(self.delay)

    def harvest(payload: bytes, out_dir: str, max_bytes: int, name: str = "x.pdf") -> tuple[int, dict]:
        fake = FakeCDP(payload)
        old_open, old_close = B.open_session, B.close_session
        B.open_session = lambda *a, **k: (fake, "sid", "tid", False, "smoke")
        B.close_session = lambda *a, **k: None
        buf = io.StringIO()
        try:
            args = argparse.Namespace(url="http://127.0.0.1/fake", out_dir=out_dir, name=name,
                                      tab=None, keep=False, settle=0.05, timeout=10,
                                      max_bytes=max_bytes, endpoint="http://127.0.0.1:9225",
                                      owner=None, new=False, close_after=False, close=False)
            with contextlib.redirect_stdout(buf):
                code = B.cmd_harvest(args)
        finally:
            B.open_session, B.close_session = old_open, old_close
        lines = [ln for ln in buf.getvalue().strip().splitlines() if ln.strip()]
        return code, (json.loads(lines[-1]) if lines else {})

    stash_before = set(glob.glob(os.path.join(tempfile.gettempdir(), "pi-cdp-stash-*")))
    d = tempfile.mkdtemp(prefix="smoke-fake-")
    try:
        ok_dir = os.path.join(d, "ok")
        code, data = harvest(b"%PDF-1.7\n" + b"x" * 4096, ok_dir, 8 << 20)
        got = sorted(os.listdir(ok_dir)) if os.path.isdir(ok_dir) else []
        add("PASS" if code == 0 and data.get("ok") else "FAIL", f"假 CDP：小文件交付 ok={data.get('ok')} err={data.get('error')}")
        add("PASS" if got == ["x.pdf"] else "FAIL", f"假 CDP：目标目录只有一个成品 {got}")
        add("PASS" if data.get("sha256") else "FAIL", "假 CDP：结果带 sha256")

        big_dir = os.path.join(d, "big")
        code2, data2 = harvest(b"\x00" * (6 << 20), big_dir, 1 << 20, name="y.bin")
        left = sorted(os.listdir(big_dir)) if os.path.isdir(big_dir) else []
        add("PASS" if code2 != 0 and data2.get("error") == "E_DOWNLOAD_TOO_LARGE" else "FAIL",
            f"假 CDP：超限中止 {data2.get('error')} bytes={data2.get('bytes')}")
        add("PASS" if left == [] else "FAIL", f"假 CDP：超限后目标目录为空 {left}")

        html_dir = os.path.join(d, "html")
        code3, data3 = harvest(b"<!DOCTYPE html><html>blocked</html>", html_dir, 8 << 20, name="z.pdf")
        left3 = sorted(os.listdir(html_dir)) if os.path.isdir(html_dir) else []
        add("PASS" if code3 != 0 and "html" in str(data3.get("error")) else "FAIL",
            f"假 CDP：HTML 被拒 {data3.get('error')}")
        add("PASS" if left3 == [] else "FAIL", f"假 CDP：HTML 没有落盘 {left3}")
    finally:
        shutil.rmtree(d, ignore_errors=True)
        after = set(glob.glob(os.path.join(tempfile.gettempdir(), "pi-cdp-stash-*")))
        add("PASS" if after == stash_before else "FAIL", f"假 CDP：暂存区已清理 {sorted(after - stash_before)}")


def check_harvest_behaviour(doctor: dict) -> None:
    """行为检查：本地 HTTP 服务 + 真实 harvest。无 CDP 时全部 SKIP。"""
    if str(doctor.get("cdp")) != "up":
        add("SKIP", f"harvest 行为检查：CDP 未连通（cdp={doctor.get('cdp')}）")
        return

    srv, base = serve()
    out = tempfile.mkdtemp(prefix="smoke-out-")
    stash_before = set(glob.glob(os.path.join(tempfile.gettempdir(), "pi-cdp-stash-*")))
    try:
        code, data = run_cdp("harvest", base + "/small.pdf", "--out-dir", out,
                             "--name", "x.pdf", "--timeout", "40", "--new", "--close", timeout=90)
        got = sorted(os.listdir(out))
        add("PASS" if code == 0 and data.get("ok") else "FAIL",
            f"harvest 小文件: {data.get('error') or 'ok'} bytes={data.get('bytes')}")
        add("PASS" if got == ["x.pdf"] else "FAIL", f"目标目录只有一个成品（{got}）")
        add("PASS" if data.get("delivered") and data.get("atomic") else "FAIL",
            f"原子交付读数 delivered={data.get('delivered')} atomic={data.get('atomic')}")
        add("PASS" if data.get("sha256") else "FAIL", "结果带 sha256")
        add("PASS" if data.get("staged") else "FAIL", "下载先进暂存（staged=true）")

        code2, data2 = run_cdp("harvest", base + "/slow.bin", "--out-dir", out,
                               "--max-bytes", "1048576", "--timeout", "30", "--new", "--close", timeout=90)
        add("PASS" if code2 != 0 and data2.get("error") == "E_DOWNLOAD_TOO_LARGE" else "FAIL",
            f"超限中止: {data2.get('error')} bytesSeen={data2.get('bytesSeen')}")
        add("PASS" if sorted(os.listdir(out)) == ["x.pdf"] else "FAIL",
            f"超限后目标目录没有半成品（{sorted(os.listdir(out))}）")

        code3, data3 = run_cdp("harvest", base + "/blocked.html", "--out-dir", out,
                               "--name", "y.pdf", "--timeout", "30", "--new", "--close", timeout=90)
        add("PASS" if code3 != 0 and "html" in str(data3.get("error", "")) else "FAIL",
            f"HTML 中间页被拒: {data3.get('error')}")
        add("PASS" if sorted(os.listdir(out)) == ["x.pdf"] else "FAIL",
            f"被拒文件没有落进目标目录（{sorted(os.listdir(out))}）")
    except Exception as e:  # noqa: BLE001
        add("FAIL", f"harvest 行为检查异常: {type(e).__name__}: {e}")
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(out, ignore_errors=True)
        stash_after = set(glob.glob(os.path.join(tempfile.gettempdir(), "pi-cdp-stash-*")))
        add("PASS" if stash_after == stash_before else "FAIL",
            f"暂存目录已清理（残留 {sorted(stash_after - stash_before)}）")


def check_owner() -> None:
    """owner 归属：消毒、slug、读写隔离、端点锁，全都不需要浏览器。"""
    import browser_owner as O

    cases = {"pi": "pi", "my agent": "my_agent", "a/b\\c": "a_b_c", "": "default", "..": None}
    bad = []
    for k, want in cases.items():
        got = O.normalize_owner(k)
        if want is None:
            if not got.startswith("owner-"):
                bad.append(f"{k!r}->{got!r}")
        elif got != want:
            bad.append(f"{k!r}->{got!r}")
    add("PASS" if not bad else "FAIL", f"owner 消毒 {len(cases)} 例" + ("" if not bad else f"：{bad}"))
    add("PASS" if O.normalize_owner("..") not in (".", "..", "") else "FAIL",
        f"owner 不会是纯点号（{O.normalize_owner('..')}）")
    add("PASS" if O.endpoint_slug("http://127.0.0.1:9225") == "127.0.0.1_9225" else "FAIL",
        f"端点 slug 无非法字符（{O.endpoint_slug('http://127.0.0.1:9225')}）")

    d = tempfile.mkdtemp(prefix="smoke-owner-")
    old = os.environ.get("BROWSER_STATE_DIR")
    os.environ["BROWSER_STATE_DIR"] = d
    ep = "http://127.0.0.1:9225"
    try:
        O.write_worktab(ep, "tid-a", "pa")
        O.write_worktab(ep, "tid-b", "pb")
        add("PASS" if O.read_worktab(ep, "pa") == "tid-a" else "FAIL", "owner 工作页各管各的")
        add("PASS" if O.list_owners(ep) == {"pa": "tid-a", "pb": "tid-b"} else "FAIL",
            f"list_owners 能查出全部归属（{O.list_owners(ep)}）")
        O.write_worktab(ep, None, "pa")
        add("PASS" if O.read_worktab(ep, "pa") is None and "pa" not in O.list_owners(ep) else "FAIL",
            "清工作页只清自己的")
        f = O._owner_file(ep, "..")
        add("PASS" if os.path.dirname(f) == os.path.join(d, "owners", O.endpoint_slug(ep))
            and f.endswith(".json") else "FAIL", f"状态文件没跑出 owner 目录（{f}）")
        try:
            with O.endpoint_lock(ep, timeout=0.4):
                with O.endpoint_lock(ep, timeout=0.4):
                    pass
            add("FAIL", "端点锁应该互斥")
        except O.OwnerLockTimeout:
            add("PASS", "端点锁互斥（第二个拿不到会超时）")
        with O.endpoint_lock(ep, timeout=0.4):
            pass
        add("PASS", "解锁后能再拿到")
    finally:
        if old is None:
            os.environ.pop("BROWSER_STATE_DIR", None)
        else:
            os.environ["BROWSER_STATE_DIR"] = old
        shutil.rmtree(d, ignore_errors=True)



def check_locks() -> None:
    """两级锁：端点锁只保护选页，操作锁保护整段操作；不同 key 不该互相阻塞。"""
    import browser_owner as O

    d = tempfile.mkdtemp(prefix="smoke-locks-")
    old = os.environ.get("BROWSER_STATE_DIR")
    os.environ["BROWSER_STATE_DIR"] = d
    ep = "http://127.0.0.1:9225"
    try:
        try:
            with O.op_lock(ep, "page-abc", timeout=0.4):
                with O.op_lock(ep, "page-abc", timeout=0.4):
                    pass
            add("FAIL", "操作锁应该互斥")
        except O.OwnerLockTimeout:
            add("PASS", "操作锁互斥（同页第二个调用会等）")

        try:
            with O.op_lock(ep, "page-abc", timeout=0.4):
                with O.op_lock(ep, "page-def", timeout=0.4):
                    pass
            add("PASS", "不同页的操作锁互不阻塞")
        except O.OwnerLockTimeout:
            add("FAIL", "不同页的锁不该互相阻塞")

        try:
            with O.endpoint_lock(ep, timeout=0.4):
                with O.op_lock(ep, "page-abc", timeout=0.4):
                    pass
            add("PASS", "端点锁与操作锁是两把锁")
        except O.OwnerLockTimeout:
            add("FAIL", "端点锁不该挡住操作锁")
    finally:
        if old is None:
            os.environ.pop("BROWSER_STATE_DIR", None)
        else:
            os.environ["BROWSER_STATE_DIR"] = old
        shutil.rmtree(d, ignore_errors=True)


def check_mcp() -> None:
    """MCP 握手 + 工具调用 + 协议纯净性（stdout 只能有 JSON 行）。"""
    srv = str(HERE / "mcp_server.py")
    env = dict(os.environ)
    env["BROWSER_OWNER"] = "smoke-mcp"
    p = subprocess.Popen([sys.executable, srv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
                         cwd=str(HERE), env=env)
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-11-05", "clientInfo": {"name": "pi", "version": "t"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "doctor", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 5, "method": "ping"},
    ]
    try:
        for m in msgs:
            p.stdin.write(json.dumps(m) + chr(10))
        p.stdin.flush()
        got = {}
        lines = []
        for _ in range(5):  # 通知不回，所以是 5 条响应
            ln = p.stdout.readline()
            if not ln:
                break
            lines.append(ln)
            d = json.loads(ln)  # 读不出来就说明 stdout 被污染了
            got[d.get("id")] = d
        add("PASS" if len(lines) == 5 else "FAIL", f"MCP 响应行数 {len(lines)}/5（通知不回）")
        add("PASS" if all(isinstance(x, dict) and x.get("jsonrpc") == "2.0" for x in got.values())
            else "FAIL", "每行都是合法 JSON-RPC 2.0")
        init = got.get(1, {}).get("result", {})
        add("PASS" if init.get("serverInfo", {}).get("name") == "agent-browser" else "FAIL",
            f"MCP initialize 返回 serverInfo={init.get('serverInfo')}")
        tools = got.get(2, {}).get("result", {}).get("tools", [])
        add("PASS" if len(tools) == 10 else "FAIL", f"MCP tools/list 返回 {len(tools)} 个工具")
        doc = got.get(3, {}).get("result", {})
        add("PASS" if doc and doc.get("isError") is False else "FAIL",
            f"MCP 调 doctor：isError={doc.get('isError')}")
        bad = got.get(4, {})
        add("PASS" if bad.get("error", {}).get("code") == -32602 else "FAIL",
            f"未知工具返回 -32602（实际 {bad.get('error')}）")
        add("PASS" if "result" in got.get(5, {}) else "FAIL", "ping 有响应")
    finally:
        with contextlib.suppress(Exception):
            p.stdin.close()
        with contextlib.suppress(Exception):
            p.wait(timeout=15)
        with contextlib.suppress(Exception):
            p.kill()
    add("PASS" if p.returncode == 0 else "FAIL", f"MCP 关 stdin 后正常退出（rc={p.returncode}）")


def check_concurrent_owners() -> None:
    """两个 owner 并行导航：不允许拿到同一页，也不允许互相顶掉。"""
    base = [sys.executable, str(HERE / "browser_cdp.py")]
    url = "https://example.com/"
    procs = {}
    for owner in ("smoke-a", "smoke-b"):
        procs[owner] = subprocess.Popen(base + ["nav", url, "--new", "--owner", owner],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8", cwd=str(HERE))
    outs = {}
    for owner, p in procs.items():
        so, _se = p.communicate(timeout=120)
        try:
            outs[owner] = json.loads(so.strip().splitlines()[-1])
        except Exception:
            outs[owner] = {"ok": False, "error": f"bad output: {so[:120]}"}
    ids = {o: d.get("targetId") for o, d in outs.items()}
    both = all(d.get("ok") for d in outs.values())
    add("PASS" if both else "FAIL", f"两个 owner 并行导航都成功（{ {o: d.get('ok') for o, d in outs.items()} }）")
    add("PASS" if len(set(ids.values())) == 2 and None not in ids.values() else "FAIL",
        f"并行导航拿到不同页（{ids}）")
    for owner in outs:
        with contextlib.suppress(Exception):
            subprocess.run(base + ["close", "--owner", owner], capture_output=True, timeout=60)


def main() -> int:
    check_compile()
    check_configs()
    check_pac_and_launchers()
    doctor = check_doctor()
    check_pure()
    check_owner()
    check_locks()
    check_mcp()
    check_harvest_fake()
    check_harvest_behaviour(doctor)
    if doctor.get("cdp") == "up":
        check_concurrent_owners()
    else:
        add("SKIP", "并发 owner 检查：CDP 没起")

    fails = [m for lv, m in results if lv == "FAIL"]
    warns = [m for lv, m in results if lv == "WARN"]
    skips = [m for lv, m in results if lv == "SKIP"]
    for lv, m in results:
        print(f"{lv:<5} {m}")
    print(f"\n{sum(1 for lv, _ in results if lv == 'PASS')} PASS / "
          f"{len(skips)} SKIP / {len(warns)} WARN / {len(fails)} FAIL")
    if fails:
        return 1
    return 2 if (warns or skips) else 0


if __name__ == "__main__":
    sys.exit(main())
