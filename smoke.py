#!/usr/bin/env python3
"""smoke.py — browser-agent 冒烟检查（只读，不启动浏览器）

用途：重构前的安全网。每次改代码后跑一遍。
    python smoke.py
退出码：0 全过；1 有 FAIL；2 有 WARN 但无 FAIL。

检查项：
  1. 源码可编译
  2. 两个引擎的 config.json 字段与浏览器路径
  3. PAC 文件内容
  4. 启动器 .vbs 存在且纯 ASCII
  5. browser_cdp.py doctor 能跑通并返回 JSON
"""
from __future__ import annotations

import json
import py_compile
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
results: list[tuple[str, str]] = []  # (PASS|WARN|FAIL, msg)


def add(level: str, msg: str) -> None:
    results.append((level, msg))


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def main() -> int:
    # 1) 编译
    files = [
        HERE / "debug_browser.py",
        HERE / "browser_cdp.py",
        HERE / "chrome" / "debug_browser.py",
    ]
    # agent-control 已退役：存在才检查，不存在不算失败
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

    # 2) 配置
    for label, cfg_path in (("edge", HERE / "config.json"), ("chrome", HERE / "chrome" / "config.json")):
        try:
            cfg = read_json(cfg_path)
            exe = Path(str(cfg.get("browser_exe", "")))
            add("PASS" if exe.is_file() else "FAIL", f"{label} 浏览器存在: {exe}")
            for key in ("name", "cdp_port", "pac_port", "pac_url", "proxy_server"):
                add("PASS" if cfg.get(key) not in (None, "") else "FAIL", f"{label}.{key} = {cfg.get(key)}")
            add("PASS" if cfg.get("proxy_server", "").endswith(":17890") else "WARN",
                f"{label}.proxy_server 指向统一端口: {cfg.get('proxy_server')}")
        except Exception as e:  # noqa: BLE001
            add("FAIL", f"读取 {cfg_path.relative_to(HERE)}: {e}")

    # 3) PAC 内容
    pac = HERE / "proxy.pac"
    try:
        body = pac.read_text(encoding="utf-8", errors="replace")
        add("PASS" if "FindProxyForURL" in body else "FAIL", "proxy.pac 含 FindProxyForURL")
        add("PASS" if "PROXY 127.0.0.1:17890" in body else "FAIL", "proxy.pac 指向 17890")
    except Exception as e:  # noqa: BLE001
        add("FAIL", f"读取 proxy.pac: {e}")

    # 4) 启动器
    for vbs in ("启动调试浏览器-Edge.vbs", "启动调试浏览器-Chrome.vbs"):
        p = HERE / vbs
        if not p.is_file():
            add("FAIL", f"缺少 {vbs}")
            continue
        raw = p.read_bytes()
        non_ascii = sum(1 for b in raw if b > 127)
        add("PASS" if non_ascii == 0 else "FAIL", f"{vbs} 纯 ASCII（非 ASCII 字节 {non_ascii}）")

    # 5) doctor
    try:
        out = subprocess.run(
            [sys.executable, str(HERE / "browser_cdp.py"), "doctor"],
            capture_output=True, text=True, timeout=30,
        )
        data = json.loads(out.stdout.strip().splitlines()[-1])
        add("PASS" if "cdp" in data else "FAIL", f"doctor 返回 JSON（cdp={data.get('cdp')}）")
        add("PASS" if data.get("proxy_port") == 17890 else "WARN", f"doctor.proxy_port={data.get('proxy_port')}")
    except Exception as e:  # noqa: BLE001
        add("FAIL", f"doctor 运行失败: {e}")

    # 汇总
    fails = [m for lv, m in results if lv == "FAIL"]
    warns = [m for lv, m in results if lv == "WARN"]
    for lv, m in results:
        print(f"{lv:<5} {m}")
    print(f"\n{sum(1 for lv, _ in results if lv == 'PASS')} PASS / {len(warns)} WARN / {len(fails)} FAIL")
    if fails:
        return 1
    return 2 if warns else 0


if __name__ == "__main__":
    sys.exit(main())
