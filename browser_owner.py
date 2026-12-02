#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""browser_owner — 多 agent 共用一个调试浏览器时的「标签页归属」。

问题：一个 Edge 实例、多个 agent 各起自己的 MCP 进程连 9225。
如果所有进程共用一份全局 worktab，A 的 nav 会顶掉 B 正在看的页。

做法：
  · 工作页按 owner 分管，记在 `<state>/owners/<端点 slug>/<owner>.json`；
  · 一次调用若只占用一个端点，就对该端点目录加文件锁（Windows 用 msvcrt，其余 fcntl）；
  · owner 一律消毒成 Windows 合法文件名，`..` / 分隔符 / 非法字符不会跑出目录；
  · 单进程抢锁有上限（befitting 浏览器卡死），超时抛 OwnerLockTimeout，由上层转成错误响应。

端点 slug：`http://127.0.0.1:9225` -> `127.0.0.1_9225`（冒号在 Windows 路径里非法，换下划线）。

默认 owner：环境变量 BROWSER_OWNER 优先，否则 "default"。
不用 MCP 时（直接跑 CLI）行为与以前一致，只是额外带上 owner 维度。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import time

DEFAULT_OWNER = "default"
_SLUG_BAD = re.compile(r"[^0-9A-Za-z._-]+")


class OwnerLockTimeout(RuntimeError):
    """等端点锁超时：浏览器或别的 agent 长久占用。"""


def state_root() -> str:
    """状态目录：BROWSER_STATE_DIR 优先，否则 %USERPROFILE%\\browser-state。"""
    env = (os.environ.get("BROWSER_STATE_DIR") or "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(os.path.expanduser("~"), "browser-state")


def normalize_owner(name: str | None) -> str:
    """owner 名称消毒：只留字母数字 . _ -，其余换 _，去首尾点，空则 default。"""
    s = (name or "").strip()
    if not s:
        return DEFAULT_OWNER
    s = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in s)
    s = s.strip(".")
    if not s:
        fallback = "owner-" + hashlib.sha1((name or "").encode("utf-8", "replace")).hexdigest()[:8]
        return fallback
    return s[:48]


def current_owner() -> str:
    return normalize_owner(os.environ.get("BROWSER_OWNER") or DEFAULT_OWNER)


def endpoint_slug(endpoint: str) -> str:
    s = (endpoint or "").strip()
    s = re.sub(r"^[a-zA-Z]+://", "", s)
    s = s.rstrip("/")
    s = _SLUG_BAD.sub("_", s)
    s = s.strip(".")
    return s or "endpoint"


def _owner_dir(endpoint: str) -> str:
    return os.path.join(state_root(), "owners", endpoint_slug(endpoint))


def _owner_file(endpoint: str, owner: str) -> str:
    return os.path.join(_owner_dir(endpoint), normalize_owner(owner) + ".json")


def _lock_path(endpoint: str) -> str:
    return os.path.join(_owner_dir(endpoint), ".lock")


def read_worktab(endpoint: str, owner: str | None = None) -> str | None:
    """读这个 owner 在该端点上的工作页 id；没有或文件坏了都返回 None。"""
    owner = normalize_owner(owner or current_owner())
    try:
        with open(_owner_file(endpoint, owner), encoding="utf-8") as f:
            rec = json.load(f)
        tid = rec.get("targetId")
        return tid or None
    except Exception:
        return None


def write_worktab(endpoint: str, target_id: str | None, owner: str | None = None) -> None:
    """写 / 清这个 owner 的工作页。写失败不影响主流程（下次会重新选页）。"""
    owner = normalize_owner(owner or current_owner())
    path = _owner_file(endpoint, owner)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if target_id:
            rec = {"owner": owner, "endpoint": endpoint, "targetId": target_id,
                   "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S")}
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        else:
            with contextlib.suppress(OSError):
                os.unlink(path)
    except Exception:
        pass


def list_owners(endpoint: str) -> dict:
    """列出该端点上所有 owner 的工作页：{owner: targetId}。"""
    out = {}
    d = _owner_dir(endpoint)
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                rec = json.load(f)
            if rec.get("targetId"):
                out[rec.get("owner") or fn[:-5]] = rec["targetId"]
        except Exception:
            continue
    return out


# ------------------------------------------------------------------ 锁
#
# 两级：
#   · endpoint_lock —— 只保护「选页 / 认领 / 写归属」这一小段，防两个调用同时挑中同一页；
#   · op_lock(key)  —— 保护一段完整操作（同一个页、或全局的 "download"），
#     保证「导航→读→取」期间没有第二个调用插进来。
# 分开是因为导航本身可能几十秒，把选页锁扩成操作锁会让整个端点串行化。

_LOCK_BAD = re.compile(r"[^0-9A-Za-z._-]+")


def _lock_filename(key: str) -> str:
    k = _LOCK_BAD.sub("_", (key or "").strip()).strip(".") or "lock"
    return k[:80] + ".lock"


def _lock_dir() -> str:
    return os.path.join(state_root(), "locks")


def op_lock_path(endpoint: str, key: str) -> str:
    return os.path.join(_lock_dir(), endpoint_slug(endpoint), _lock_filename(key))


if sys.platform == "win32":
    @contextlib.contextmanager
    def _file_lock(path: str, what: str, timeout: float, poll: float):
        import msvcrt
        os.makedirs(os.path.dirname(path), exist_ok=True)
        f = open(path, "a+b")
        end = None if timeout <= 0 else time.time() + timeout
        try:
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if end is not None and time.time() >= end:
                        raise OwnerLockTimeout(f"{what} busy: 等了 {timeout:.0f}s 仍被占着")
                    time.sleep(poll)
            try:
                yield
            finally:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            f.close()
else:
    @contextlib.contextmanager
    def _file_lock(path: str, what: str, timeout: float, poll: float):
        import fcntl
        os.makedirs(os.path.dirname(path), exist_ok=True)
        f = open(path, "a+b")
        end = None if timeout <= 0 else time.time() + timeout
        try:
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if end is not None and time.time() >= end:
                        raise OwnerLockTimeout(f"{what} busy: 等了 {timeout:.0f}s 仍被占着")
                    time.sleep(poll)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def endpoint_lock(endpoint: str, timeout: float = 30.0, poll: float = 0.1):
    """选页窗口锁。timeout<=0 表示无限等。"""
    return _file_lock(_lock_path(endpoint), f"endpoint {endpoint}", timeout, poll)


def op_lock(endpoint: str, key: str, timeout: float = 180.0, poll: float = 0.1):
    """完整操作锁。key 用 targetId（同页串行）或 "download"（下载全局串行）。"""
    return _file_lock(op_lock_path(endpoint, key), f"op {key}", timeout, poll)


if __name__ == "__main__":
    ep = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9225"
    print(json.dumps({"state_dir": state_root(), "endpoint": ep,
                      "slug": endpoint_slug(ep), "owner": current_owner(),
                      "owners": list_owners(ep)}, ensure_ascii=False, indent=2))
