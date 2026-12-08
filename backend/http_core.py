# -*- coding: utf-8 -*-
"""Framework-agnostic handlers."""
from __future__ import annotations

import base64
import json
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


def boot() -> None:
    ensure_users()
    ensure_db()
    seed_data()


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
        return html_bytes(path.lstrip("/")) + (None, None, None)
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
        return json_bytes(policy_bundle()) + (None, None, None)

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
    if method == "GET" and path == "/api/gate/reconcile":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        from services.archives_svc import reconcile
        from services.window_svc import lock_bundle
        bundle = reconcile()
        bundle["lock"] = lock_bundle()
        # 联读门闩：账实分叉即红，供五页 readiness 统一消费
        checks = [{
            "title": "归档冻结窗对账",
            "ok": bundle["progress_card"]["red"] == 0,
            "detail": (
                "全部按 inflate_job 冻结窗对齐"
                if bundle["progress_card"]["red"] == 0
                else f"有{bundle['progress_card']['red']}条归档窗边偏离冻结窗，判红禁假绿"
            ),
        }, {
            "title": "活跑锁",
            "ok": True,
            "detail": ("活跑中：正式窗只读" if bundle["lock"]["locked"] else "空闲：可调整正式窗"),
        }]
        bundle["readiness"] = {"summary_zh": "账实联查（跨表同事务口径）", "checks": checks}
        return json_bytes(bundle) + (None, None, None)

    # ---- 滑窗策略：活跑锁 / 冻结窗 / 影子窗（热修前向兼容，老进程未加载时走 404）----
    if path.startswith("/api/window"):
        try:
            u = require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        from services import window_svc
        actor = u["username"]
        try:
            if method == "GET" and path == "/api/window/state":
                return json_bytes(window_svc.state_bundle()) + (None, None, None)
            # 所有改窗写口必须 dispatcher，observer 在进入活跑锁判断前即被 403 拦下
            try:
                require_write(req)
            except PermissionError as e:
                return json_bytes({"error": str(e)}, 403) + (None, None, None)
            if method == "POST" and path == "/api/window/intent":
                payload = body or {}
                out = window_svc.propose_window(
                    payload.get("window_limit"), actor, payload.get("base_version"))
                return json_bytes(out) + (None, None, None)
            if method == "POST" and path == "/api/window/promote":
                payload = body or {}
                out = window_svc.promote_shadow(payload.get("base_version"), actor)
                return json_bytes(out) + (None, None, None)
            if method == "POST" and path == "/api/window":
                payload = body or {}
                out = window_svc.overwrite_formal(payload.get("window_limit"), actor)
                return json_bytes(out) + (None, None, None)
        except ValueError as e:
            return json_bytes({"error": str(e)}, 400) + (None, None, None)
        except window_svc.WindowLocked as e:
            return json_bytes({"error": str(e), "code": "LIVE_LOCKED"}, 409) + (None, None, None)
        except window_svc.VersionConflict as e:
            return json_bytes({"error": str(e), "code": "VERSION_DRIFT"}, 409) + (None, None, None)
        return json_bytes({"error": "unknown window action"}, 404) + (None, None, None)

    # ---- 不停服热修：重放迁移 + 重载服务模块，进程不退出、监听 socket 不变 ----
    if method == "POST" and path == "/api/admin/reload":
        try:
            require_write(req)
        except PermissionError as e:
            return json_bytes({"error": str(e)}, 403) + (None, None, None)
        import importlib
        import db as _db
        reloaded = []
        importlib.reload(_db)
        _db.ensure_db()
        reloaded.append("db")
        # 先重载叶子服务模块，再重载 services 包本身以刷新包属性缓存；
        # 路由处理函数内每次都 from services import window_svc，故能拿到新模块。
        # 不重载 http_core 自身，避免执行中的模块自替换。
        for name in ("services.policy", "services.rules", "services.window_svc",
                     "services.inflate_svc", "services.archives_svc", "services.mal_gate"):
            importlib.import_module(name)
            importlib.reload(importlib.import_module(name))
            reloaded.append(name)
        import services as _services_pkg
        importlib.reload(_services_pkg)
        reloaded.append("services")
        # 运行时标记：探针改 sentinel 文件后调本接口，同进程应读到新值（证明非停服）
        sentinel = ""
        sp = Path(os.environ.get("MALFRAME_DATA", "/data")) / "hotfix_sentinel.txt"
        if sp.is_file():
            sentinel = sp.read_text(encoding="utf-8").strip()
        from services.window_svc import HOTFIX_REVISION
        return json_bytes({"ok": True, "hot_patch": "no-restart", "reloaded": reloaded,
                          "pid": os.getpid(), "sentinel": sentinel,
                          "window_revision": HOTFIX_REVISION}) + (None, None, None)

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
