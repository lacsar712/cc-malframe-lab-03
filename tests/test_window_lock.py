# -*- coding: utf-8 -*-
"""活跑锁 / 冻结窗 / 影子窗 收口测试。

三类事故夹具：
  甲（失败测甲）：解压活跑期间窗口参数边被覆写、正式窗列被改。
  乙（失败测乙）：归档进度对账把活改窗误标成可展开（假绿）。
  争用失败测：双终端（同单号）抢改窗口，正式窗边不得互相覆盖，偏了即失败。

所有写口都走 http_core.handle 派发，确保拦的是真实 HTTP 路由而不是只冻前端输入。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
RUNNING = "进行中"
CLOSED = "已完成"


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("MALFRAME_DATA", str(tmp_path))
    monkeypatch.setenv("LAB_FRONTEND", str(FRONTEND))
    import importlib

    import db
    import http_core
    importlib.reload(db)
    http_core.boot()

    class Client:
        def __init__(self):
            self.cookies: dict[str, str] = {}
            self.headers: dict[str, str] = {}

        def call(self, method, path, body=None):
            st, raw, _ct, set_c, _del_c, _redir = http_core.handle(
                method, path, body, dict(self.cookies), dict(self.headers)
            )
            if set_c:
                self.cookies[set_c[0]] = set_c[1]
                self.headers["X-Malframe-Token"] = set_c[1]
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            return st, payload

        def login(self, username="admin", password="admin123"):
            st, payload = self.call("POST", "/api/login", {"username": username, "password": password})
            assert st == 200, payload
            return self

        def create_inflate(self, job_no="INF-RUN", status=RUNNING, window_limit=16):
            st, payload = self.call("POST", "/api/inflate", {
                "job_no": job_no, "frame_no": "FRM-01", "algo": "zlib",
                "ratio": 2.5, "status": status, "window_limit": window_limit,
            })
            assert st == 200, payload
            return payload["item"]

        def set_status(self, item_id, status):
            return self.call("POST", f"/api/inflate/{item_id}/status", {"status": status})

        def window_state(self):
            st, payload = self.call("GET", "/api/window/state")
            assert st == 200, payload
            return payload

        def propose_window(self, limit, base_version=None):
            body = {"window_limit": limit}
            if base_version is not None:
                body["base_version"] = base_version
            return self.call("POST", "/api/window/intent", body)

        def promote(self, base_version):
            return self.call("POST", "/api/window/promote", {"base_version": base_version})

        def create_archive(self, arc_no, job_no, window_limit, inner_count=1, depth=1):
            return self.call("POST", "/api/archives", {
                "arc_no": arc_no, "job_no": job_no, "inner_count": inner_count,
                "depth": depth, "status": "待展", "window_limit": window_limit,
            })

        def reconcile(self):
            st, payload = self.call("GET", "/api/gate/reconcile")
            assert st == 200, payload
            return payload

    return Client().login()


def _formal(window_state):
    return window_state["formal"]


# ---------- 失败测甲：活跑期间禁止覆写正式窗边 ----------

def test_a_live_run_blocks_formal_window_overwrite(api):
    job = api.create_inflate(status=RUNNING, window_limit=16)
    before = _formal(api.window_state())

    # 直写正式窗必须被活跑锁拒绝
    st, payload = api.call("POST", "/api/window", {"window_limit": 99})
    assert st == 409, payload
    assert "活跑" in payload["error"]

    after = _formal(api.window_state())
    assert after["window_limit"] == before["window_limit"] == 16
    assert after["version"] == before["version"]

    # 活跑行带着冻结窗，且标记为活跑
    st, rows = api.call("GET", "/api/inflate")
    live = next(r for r in rows["items"] if r["id"] == job["id"])
    assert live["status"] == RUNNING
    assert live["window_frozen"] == 1
    assert live["window_limit"] == 16
    assert live["lock_state"] == "live"

    # 影子窗存在但不得当正式
    st, payload = api.propose_window(99)
    assert st == 200, payload
    state = api.window_state()
    assert state["shadow"]["window_limit"] == 99
    assert state["shadow"]["state"] == "pending"
    assert state["formal"]["window_limit"] == 16
    assert state["lock"]["locked"] is True

    # 活跑期间提升影子窗同样被拒
    st, payload = api.promote(base_version=state["formal"]["version"])
    assert st == 409


def test_a_closed_run_releases_lock_and_allows_promotion(api):
    job = api.create_inflate(status=RUNNING, window_limit=16)
    api.propose_window(32)
    state = api.window_state()
    assert state["lock"]["locked"] is True

    # 闭解
    st, payload = api.set_status(job["id"], CLOSED)
    assert st == 200, payload
    state = api.window_state()
    assert state["lock"]["locked"] is False
    assert state["formal"]["window_limit"] == 16  # 闭解前正式窗未被偷改

    # 闭解后才允许把新窗集合提升为正式
    st, payload = api.promote(base_version=state["formal"]["version"])
    assert st == 200, payload
    state = api.window_state()
    assert state["formal"]["window_limit"] == 32
    assert state["formal"]["version"] == 2
    assert state["shadow"] is None


# ---------- 失败测乙：归档对账必须读冻结窗，活改不得刷成假绿 ----------

def test_b_archive_reconcile_uses_frozen_window_not_live_formal(api):
    job = api.create_inflate(job_no="INF-RUN", status=RUNNING, window_limit=16)
    # 归档进度卡片若按当前正式窗（已被活改意图污染的口径）对账，就会把 32 判成可展开假绿
    api.propose_window(32)
    st, arc = api.create_archive("ARC-LIVE", "INF-RUN", window_limit=16)
    assert st == 200, arc

    rec = api.reconcile()
    rows = {r["arc_no"]: r for r in rec["archive_reconcile"]}
    row = rows["ARC-LIVE"]
    # 对账基准必须是解压主行冻结窗，而不是现行正式窗/影子窗
    assert row["frozen_window_limit"] == 16
    assert row["effective_window_limit"] == 16
    assert row["formal_window_limit"] == 16
    assert row["shadow_window_limit"] == 32
    assert row["match_frozen"] is True
    assert row["expandable"] is True

    # 造一条偏窗归档：用影子窗 32 落账，必须判红，不得假绿
    st, bad = api.create_archive("ARC-DRIFT", "INF-RUN", window_limit=32)
    assert st == 200, bad
    rec = api.reconcile()
    rows = {r["arc_no"]: r for r in rec["archive_reconcile"]}
    drift = rows["ARC-DRIFT"]
    assert drift["match_frozen"] is False
    assert drift["expandable"] is False
    assert drift["severity"] == "red"
    assert any(c["ok"] is False for c in rec["readiness"]["checks"])


def test_b_no_dual_badges_live_and_closed_are_mutually_exclusive(api):
    job = api.create_inflate(status=RUNNING, window_limit=8)
    st, rows = api.call("GET", "/api/inflate")
    live = next(r for r in rows["items"] if r["job_no"] == "INF-RUN")
    assert live["lock_state"] == "live"
    assert live["closed_badge"] == 0
    assert live["live_badge"] == 1

    api.set_status(job["id"], CLOSED)
    st, rows = api.call("GET", "/api/inflate")
    closed = next(r for r in rows["items"] if r["job_no"] == "INF-RUN")
    assert closed["lock_state"] == "closed"
    assert closed["live_badge"] == 0
    assert closed["closed_badge"] == 1


# ---------- 争用失败测：双终端抢改，正式窗边不得互相覆盖 ----------

def test_contention_concurrent_window_writes_keep_one_formal_edge(api):
    api.create_inflate(status=RUNNING, window_limit=16)
    state = api.window_state()
    base = state["formal"]["version"]

    # 两个终端各拿同一份基线版本，各自提交不同窗边
    term_a = api.propose_window(24, base_version=base)
    term_b = api.propose_window(48, base_version=base)
    assert term_a[0] == 200 and term_b[0] == 200

    # 闭解后抢提升：只有持最新正式版本的一方能赢，输的一方 409，正式窗不被覆盖
    running = api.call("GET", "/api/inflate")[1]["items"]
    job_id = next(r["id"] for r in running if r["status"] == RUNNING)
    api.set_status(job_id, CLOSED)

    st_first, first = api.promote(base_version=base)
    assert st_first == 200, first
    state = api.window_state()
    winner_limit = state["formal"]["window_limit"]
    assert winner_limit in (24, 48)
    assert state["formal"]["version"] == base + 1

    # 持旧版本的第二个终端再提升必须失败，正式窗保持赢方口径
    st_second, second = api.promote(base_version=base)
    assert st_second == 409, second
    state = api.window_state()
    assert state["formal"]["window_limit"] == winner_limit
    assert state["formal"]["version"] == base + 1


def test_contention_dueling_direct_writes_both_rejected_under_lock(api):
    api.create_inflate(status=RUNNING, window_limit=16)
    # 双终端绕过影子直抢正式窗：活跑锁下双方都必须被拒，正式窗列零变更
    st1, p1 = api.call("POST", "/api/window", {"window_limit": 24})
    st2, p2 = api.call("POST", "/api/window", {"window_limit": 48})
    assert st1 == 409 and st2 == 409
    formal = _formal(api.window_state())
    assert formal["window_limit"] == 16


def test_observer_cannot_write_window(api):
    # 切到只读账号 observer
    st, payload = api.call("POST", "/api/login", {"username": "observer", "password": "admin123"})
    assert st == 200
    # 读允许
    st, _ = api.call("GET", "/api/window/state")
    assert st == 200
    # 三类写口全部 403
    assert api.call("POST", "/api/window", {"window_limit": 99})[0] == 403
    assert api.call("POST", "/api/window/intent", {"window_limit": 99})[0] == 403
    assert api.call("POST", "/api/window/promote", {"base_version": 1})[0] == 403
    # 重新登回 admin，避免污染后续夹具
    api.login()


def test_cross_table_reject_is_atomic(api):
    """跨表压迫：活跑主行存在时，正式窗写入在同事务内被拒，影子窗不得晋升正式列。"""
    api.create_inflate(status=RUNNING, window_limit=16)
    api.propose_window(64)
    state = api.window_state()
    # 正式窗列仍是 16，影子 64 单列存放
    assert state["formal"]["window_limit"] == 16
    assert state["shadow"]["window_limit"] == 64
    assert int(state["shadow"]["is_formal"]) == 0

    import db
    with db.connect() as conn:
        formal_limit = conn.execute(
            "SELECT window_limit FROM window_policy WHERE is_formal=1"
        ).fetchone()["window_limit"]
        shadow_is_formal = conn.execute(
            "SELECT is_formal FROM window_shadow ORDER BY id DESC LIMIT 1"
        ).fetchone()["is_formal"]
    assert formal_limit == 16
    assert shadow_is_formal == 0
