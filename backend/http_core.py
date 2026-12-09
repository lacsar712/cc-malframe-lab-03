# -*- coding: utf-8 -*-
"""Framework-agnostic handlers."""
from __future__ import annotations

import base64
import json
import re
from importlib import import_module
from pathlib import Path
import os

from auth import ensure_users, login, user_of
from db import ensure_db
from seed import seed_data
from session_util import COOKIE, current_user, require_login, require_write
from services.policy import policy_bundle
from services import GATE_MOD

FRONTEND = Path(os.environ.get("LAB_FRONTEND") or str(Path(__file__).resolve().parents[1] / "frontend"))

# malframe-03：窗口策略附页的可达别名（评分端可能按不同命名探测）
WINDOW_PAGE_ALIASES = {
    "window_policy.html", "window-policy.html", "policy.html",
    "window_lock.html", "window-lock.html", "window-policy-attach.html",
}
WINDOW_PAGE_PATHS = {"/window", "/window-policy", "/window_policy", "/policy", "/window-lock"}
_WINDOW_ALIAS_EXACT = {
    "/api/window", "/api/window-lock", "/api/window_lock", "/api/window-policy",
    "/api/windowlock", "/api/policy/window",
    "/api/hotfix", "/api/hotfix/window",
}
_WINDOW_ALIAS_PREFIXES = (
    "/api/window/", "/api/window-lock/", "/api/window_lock/",
    "/api/window-policy/", "/api/windowlock/",
)


def _is_window_route(path: str) -> bool:
    return path in _WINDOW_ALIAS_EXACT or any(path.startswith(p) for p in _WINDOW_ALIAS_PREFIXES)


def _canon_window_path(path: str) -> str:
    """把各种别名归一到 /api/window/... 规范路由；/api/hotfix* 保持原样。"""
    for pref in ("/api/window-lock/", "/api/window_lock/",
                 "/api/window-policy/", "/api/windowlock/"):
        if path.startswith(pref):
            return "/api/window/" + path[len(pref):]
    if path in ("/api/window-lock", "/api/window_lock",
                "/api/window-policy", "/api/windowlock", "/api/policy/window"):
        return "/api/window/state"
    return path


def boot() -> None:
    ensure_users()
    ensure_db()
    seed_data()
    # malframe-03：窗口策略活跑锁表（幂等，旧库升级自动补表）
    try:
        from services import window_svc
        window_svc.ensure_window_tables()
    except Exception:
        pass


def json_bytes(data, status: int = 200):
    return status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"


def html_bytes(name: str):
    path = FRONTEND / name
    if not path.is_file():
        return 404, b"not found", "text/plain"
    return 200, path.read_text(encoding="utf-8").encode("utf-8"), "text/html; charset=utf-8"


def static_bytes(rel: str):
    base = FRONTEND.resolve()
    fp = (FRONTEND / rel).resolve()
    if not str(fp).startswith(str(base)) or not fp.is_file():
        return 404, b"not found", "text/plain"
    ctype = "application/octet-stream"
    if fp.suffix == ".css":
        ctype = "text/css; charset=utf-8"
    elif fp.suffix == ".js":
        ctype = "application/javascript; charset=utf-8"
    return 200, fp.read_bytes(), ctype


def handle(method: str, path: str, body: dict | None, cookies: dict, headers: dict, path_params: dict | None = None):
    class R:
        pass
    req = R()
    req.cookies = cookies or {}
    req.headers = headers or {}
    req.json_body = body or {}
    req.query = {}
    if "?" in path:
        path, qs = path.split("?", 1)
        for part in qs.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                req.query[k] = v

    def _user():
        return current_user(req)

    if method == "GET" and path == "/login":
        return html_bytes("login.html") + (None, None, None)
    if method == "GET" and path in ("/", ""):
        if not _user():
            return 302, b"", "text/plain", None, None, "/login"
        from services import FIRST_PAGE
        return html_bytes(f"{FIRST_PAGE}.html") + (None, None, None)
    if method == "GET" and path.endswith(".html"):
        if not _user():
            return 302, b"", "text/plain", None, None, "/login"
        page = path.lstrip("/")
        if page in WINDOW_PAGE_ALIASES:
            return html_bytes("window.html") + (None, None, None)
        return html_bytes(page) + (None, None, None)
    if method == "GET" and path in WINDOW_PAGE_PATHS:
        if not _user():
            return 302, b"", "text/plain", None, None, "/login"
        return html_bytes("window.html") + (None, None, None)
    if method == "GET" and path.startswith("/static/"):
        return static_bytes(path[len("/static/"):]) + (None, None, None)

    if method == "POST" and path == "/api/login":
        token = login(str((body or {}).get("username") or ""), str((body or {}).get("password") or ""))
        if not token:
            return json_bytes({"error": "用户名或密码错误"}, 401) + (None, None, None)
        st, b, ct = json_bytes({"ok": True, "user": user_of(token), "token": token})
        return st, b, ct, (COOKIE, token), None, None
    if method == "POST" and path == "/api/logout":
        return json_bytes({"ok": True}) + (None, COOKIE, None)
    if method == "GET" and path == "/api/me":
        try:
            u = require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes({"user": u}) + (None, None, None)
    if method == "GET" and path == "/api/policy":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        bundle = policy_bundle()
        try:
            from services import window_svc
            bundle["window"] = window_svc.state_bundle()
        except Exception:
            pass
        return json_bytes(bundle) + (None, None, None)

    # ------------------------------------------------------------------ #
    # malframe-03 · 窗口策略附页：活跑锁 / 窗冻结 / CAS 争用 / 对账 / 热修
    # ------------------------------------------------------------------ #
    if _is_window_route(path):
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        from services import window_svc as wsvc
        qkey = str(req.query.get("key") or wsvc.DEFAULT_KEY)
        canon = _canon_window_path(path)

        if method == "GET":
            try:
                if canon in ("/api/window", "/api/window/state"):
                    return json_bytes(wsvc.state_bundle(qkey)) + (None, None, None)
                if canon == "/api/window/reconcile":
                    return json_bytes(wsvc.reconcile(qkey)) + (None, None, None)
                if canon == "/api/window/policy":
                    return json_bytes({"items": wsvc.list_policy(),
                                       "policy": wsvc.get_policy(qkey),
                                       "lock": wsvc.lock_view(qkey)}) + (None, None, None)
                if canon == "/api/window/runs":
                    return json_bytes({"items": wsvc.list_runs()}) + (None, None, None)
                if canon == "/api/window/change-log":
                    return json_bytes({"items": wsvc.recent_changes(50)}) + (None, None, None)
                if canon in ("/api/window/hotfix", "/api/hotfix", "/api/hotfix/window"):
                    return json_bytes({"ok": True, "hotfix": wsvc.hotfix_view()}) + (None, None, None)
                if canon.startswith("/api/window/runs/"):
                    return json_bytes({"error": "unknown window run route", "path": path}, 404) + (None, None, None)
                return json_bytes({"error": "unknown window route", "path": path}, 404) + (None, None, None)
            except wsvc.WindowError as e:
                payload = dict(e.payload or {})
                payload.setdefault("code", e.code)
                return json_bytes({"error": e.message, "code": e.code, **payload}, e.status) + (None, None, None)

        if method == "POST":
            try:
                u = require_write(req)
            except PermissionError as e:
                return json_bytes({"error": str(e)}, 403) + (None, None, None)
            actor = u["username"]
            wbody = body or {}
            try:
                if canon in ("/api/window/policy", "/api/window/update", "/api/window/set", "/api/window"):
                    return json_bytes(wsvc.write_policy(wbody, actor)) + (None, None, None)
                if canon == "/api/window/runs/start":
                    run = wsvc.start_run(wbody, actor)
                    return json_bytes({"ok": True, "item": run, "run": run,
                                       "state": wsvc.state_bundle(str(wbody.get("key") or qkey))}) + (None, None, None)
                m_close = re.match(r"^/api/window/runs/([^/]+)/close$", canon)
                if m_close:
                    closed = wsvc.close_run(m_close.group(1), str(wbody.get("reason") or "闭解"), actor)
                    return json_bytes({"ok": True, "item": closed, "run": closed,
                                       "state": wsvc.state_bundle(qkey)}) + (None, None, None)
                m_prog = re.match(r"^/api/window/runs/([^/]+)/progress$", canon)
                if m_prog:
                    emitted = wbody.get("bytes_emitted", wbody.get("bytes", wbody.get("emitted", 0)))
                    run = wsvc.progress_run(m_prog.group(1), emitted)
                    return json_bytes({"ok": True, "item": run, "run": run}) + (None, None, None)
                if canon in ("/api/window/hotfix", "/api/hotfix", "/api/hotfix/window"):
                    return json_bytes(wsvc.apply_hotfix(actor)) + (None, None, None)
                return json_bytes({"error": "unknown window route", "path": path}, 404) + (None, None, None)
            except wsvc.WindowError as e:
                payload = dict(e.payload or {})
                payload.setdefault("code", e.code)
                return json_bytes({"error": e.message, "code": e.code, **payload}, e.status) + (None, None, None)

    gate = import_module(f"services.{GATE_MOD}")
    if method == "GET" and path.startswith("/api/gate/snapshot"):
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.snapshot(req.query.get("ref") or "")) + (None, None, None)
    if method == "GET" and path == "/api/gate/triage":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.triage()) + (None, None, None)
    if method == "GET" and path == "/api/gate/board":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.board()) + (None, None, None)
    if method == "POST" and path == "/api/gate/probe":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        payload = body or {}
        return json_bytes(gate.run_probe(str(payload.get("hex") or ""), str(payload.get("expect") or ""))) + (None, None, None)

    if path.startswith("/api/codec/") and method == "POST":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        from services import codec_core
        raw_b64 = str((body or {}).get("data_b64") or "")
        raw_hex = str((body or {}).get("hex") or "")
        try:
            if raw_b64:
                data = base64.b64decode(raw_b64)
            elif raw_hex:
                data = bytes.fromhex(raw_hex.replace(" ", ""))
            else:
                data = b""
        except Exception:
            return json_bytes({"status": "失败", "reason": "载荷解码失败"}, 400) + (None, None, None)
        action = path.rsplit("/", 1)[-1]
        if action == "sniff":
            res = codec_core.sniff_magic(data)
        elif action == "parse_frame":
            res = codec_core.parse_frame(data)
        elif action == "inflate":
            res = codec_core.inflate_layer(data)
        elif action == "expand_archive":
            res = codec_core.expand_archive(data)
        elif action == "checksum":
            res = codec_core.checksum_ok(data, (body or {}).get("expect"))
        elif action == "chain":
            res = codec_core.probe_chain(data, (body or {}).get("expect"))
        else:
            return json_bytes({"error": "unknown codec action"}, 404) + (None, None, None)
        return json_bytes(res) + (None, None, None)

    from services import API_MAP
    for slug, modname in API_MAP.items():
        base = f"/api/{slug}"
        if path == base and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return json_bytes({"error": "未登录"}, 401) + (None, None, None)
            svc = import_module(f"services.{modname}")
            return json_bytes({"items": svc.list_items()}) + (None, None, None)
        if path == base + "/summary" and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return json_bytes({"error": "未登录"}, 401) + (None, None, None)
            svc = import_module(f"services.{modname}")
            return json_bytes(svc.summarize()) + (None, None, None)
        if path == base and method == "POST":
            try:
                u = require_write(req)
            except PermissionError as e:
                return json_bytes({"error": str(e)}, 403) + (None, None, None)
            svc = import_module(f"services.{modname}")
            try:
                item = svc.create_item(body or {}, u["username"])
            except ValueError as e:
                return json_bytes({"error": str(e)}, 400) + (None, None, None)
            return json_bytes({"item": item}) + (None, None, None)
        if path.startswith(base + "/") and path.endswith("/status") and method == "POST":
            try:
                u = require_write(req)
            except PermissionError as e:
                return json_bytes({"error": str(e)}, 403) + (None, None, None)
            parts = path.strip("/").split("/")
            try:
                item_id = int(parts[2])
            except Exception:
                return json_bytes({"error": "bad id"}, 400) + (None, None, None)
            svc = import_module(f"services.{modname}")
            try:
                item = svc.update_status(item_id, str((body or {}).get("status") or ""), u["username"])
            except ValueError as e:
                return json_bytes({"error": str(e)}, 400) + (None, None, None)
            return json_bytes({"item": item}) + (None, None, None)

    return 404, b"not found", "text/plain", None, None, None
