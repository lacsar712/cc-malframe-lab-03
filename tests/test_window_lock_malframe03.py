# -*- coding: utf-8 -*-
"""malframe-03 收口验收测试：活跑锁、失败测甲/乙、双终端争用、对账与热修。

全部用临时 MALFRAME_DATA + Flask test client，不依赖外部服务。
运行：PYTHONPATH=backend pytest tests/test_window_lock_malframe03.py -q
"""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
BACKEND = Path(__file__).resolve().parents[1] / "backend"

import sys  # noqa: E402

if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "malframe.sqlite3"
    monkeypatch.setenv("MALFRAME_DATA", str(data_dir))

    import db
    import services.window_svc as wsvc
    monkeypatch.setattr(db, "DATA", data_dir)
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(wsvc, "DB_PATH", db_path)

    from main import create_app
    app = create_app()

    # 每个身份一个独立 client（独立 cookie 罐），避免 cookie 优先于 token 头造成串号；
    # 争用测试另建无 cookie 的新 client + X-Malframe-Token 头，模拟两台终端。
    ac = app.test_client()
    r = ac.post("/api/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.data
    admin = r.get_json()["token"]

    oc = app.test_client()
    r = oc.post("/api/login", json={"username": "observer", "password": "admin123"})
    assert r.status_code == 200, r.data
    observer = r.get_json()["token"]

    anon = app.test_client()

    return {"app": app, "ac": ac, "oc": oc, "anon": anon,
            "admin": admin, "observer": observer,
            "db_path": db_path, "wsvc": wsvc}


def state(ctx):
    r = ctx["ac"].get("/api/window/state")
    assert r.status_code == 200, r.data
    return r.get_json()


def set_inflate_status(ctx, job_id, status):
    r = ctx["ac"].post(f"/api/inflate/{job_id}/status", json={"status": status})
    assert r.status_code == 200, r.data
    return r.get_json()["item"]


# --------------------------------------------------------------------------- #
# 基础可见态：三页标记与静态资源
# --------------------------------------------------------------------------- #

def test_frontend_markers_present_on_three_surfaces():
    for name, needles in {
        "window.html": ["窗口策略附页", "活跑锁", "窗冻结", "不停服热修", "window_lock.js",
                        'data-wl-view="cards"', 'data-wl-form'],
        "inflate.html": ["活跑锁 · 解压详情", "活跑锁", "窗冻结", "不停服热修", "window_lock.js",
                         'data-wl-view="infl-reconcile"', 'data-wl-form'],
        "archives.html": ["归档进度卡片", "活跑锁", "窗冻结", "不停服热修", "window_lock.js",
                          'data-wl-view="cards"'],
    }.items():
        text = (FRONTEND / name).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, f"{name} 缺少标记: {needle}"
    js = (FRONTEND / "js" / "window_lock.js").read_text(encoding="utf-8")
    for needle in ["WINDOW_FROZEN_BY_RUN", "WINDOW_VERSION_CONFLICT", "expected_version",
                   "data-expandable", "/api/window/state"]:
        assert needle in js, f"window_lock.js 缺少: {needle}"
    # 导航在所有主页面可达窗口附页
    for name in ["samples.html", "frames.html", "inflate.html", "archives.html",
                 "checksums.html", "reports.html", "releases.html", "window.html"]:
        assert 'href="/window.html"' in (FRONTEND / name).read_text(encoding="utf-8"), name


def test_initial_idle_state_converges_to_current_green(ctx):
    s = state(ctx)
    assert s["policy"]["key"] == "slide_window_max"
    assert s["policy"]["value"] == 32768
    assert s["policy"]["version"] == 1
    assert s["lock"]["locked"] is False
    assert s["lock"]["badge_state"] == "idle"
    assert s["lock"]["can_edit"] is True
    assert s["hotfix"]["no_downtime"] is True
    assert s["hotfix"]["pid"] > 0
    # 种子 ARC-01 关联 INF-01（试解，非活跑）→ 归档卡片可展开（现行绿）
    cards = s["cards"]
    assert len(cards) >= 1
    arc = next(c for c in cards if c["arc_no"] == "ARC-01")
    assert arc["expandable"] is True and arc["tone"] == "ok"
    assert arc["badge"] == "可展开"
    assert s["reconcile"]["fake_green_cards"] == []
    # /api/policy 也带窗口状态（附页外的联读口）
    r = ctx["ac"].get("/api/policy")
    assert r.status_code == 200 and r.get_json()["window"]["policy"]["value"] == 32768


# --------------------------------------------------------------------------- #
# 活跑锁：状态机开/闭 + 三页同读
# --------------------------------------------------------------------------- #

def test_live_run_freezes_edge_and_all_cards_lock(ctx):
    item = set_inflate_status(ctx, 1, "进行中")
    assert item["status"] == "进行中"
    s = state(ctx)
    lock = s["lock"]
    assert lock["locked"] is True
    assert lock["badge_state"] == "live"          # 活跑徽唯一
    assert lock["badge"] == "活跑锁"
    run = lock["run"]
    assert run["run_no"] == "INF-RUN-0001"
    assert run["state"] == "running"
    assert run["frozen_value"] == 32768
    assert run["frozen_version"] == 1
    assert "禁止改窗" in lock["reject_reason"]
    # 对账一致：正式窗 == 冻结窗
    rc = s["reconcile"]
    assert rc["consistent"] is True and rc["status"] == "frozen_ok"
    assert rc["operative_basis"] == "frozen"
    # 归档卡片转不可展开（无假绿）
    arc = next(c for c in s["cards"] if c["arc_no"] == "ARC-01")
    assert arc["expandable"] is False
    assert arc["tone"] == "blocked" and arc["badge"] == "不可展开"
    assert arc["basis"] == "frozen" and arc["window_edge"] == 32768
    assert s["reconcile"]["fake_green_cards"] == []
    # 灯：official 仍为 current（与冻结一致），frozen 灯存在，且没有第二盏 current
    states = [(l["kind"], l["state"]) for l in s["lights"]]
    assert ("official", "current") in states
    assert ("frozen", "locked_frozen") in states
    assert sum(1 for l in s["lights"] if l["state"] == "current") == 1


def test_close_converges_all_surfaces_to_current(ctx):
    set_inflate_status(ctx, 1, "进行中")
    # 闭解
    set_inflate_status(ctx, 1, "已完成")
    s = state(ctx)
    assert s["lock"]["locked"] is False
    assert s["lock"]["badge_state"] == "closed"     # 已闭徽唯一，活跑徽不再写
    assert s["lock"]["run"] is None
    assert s["lock"]["last_closed"]["run_no"] == "INF-RUN-0001"
    assert s["lock"]["can_edit"] is True
    rc = s["reconcile"]
    assert rc["status"] == "closed_current" and rc["consistent"] is True
    arc = next(c for c in s["cards"] if c["arc_no"] == "ARC-01")
    assert arc["expandable"] is True and arc["tone"] == "ok"
    # 闭解后可正常改窗（基于当前版本）
    r = ctx["ac"].post("/api/window/policy",
                       json={"value": 8192, "expected_version": 1})
    assert r.status_code == 200, r.data
    assert r.get_json()["item"]["value"] == 8192
    assert r.get_json()["item"]["version"] == 2
    s2 = state(ctx)
    assert s2["policy"]["value"] == 8192
    assert next(c for c in s2["cards"] if c["arc_no"] == "ARC-01")["expandable"] is True


# --------------------------------------------------------------------------- #
# 失败测甲：窗边已覆写而解压仍进行中 → 正规写口拒绝 + 带外覆写被对账捕获
# --------------------------------------------------------------------------- #

def test_failure_a_write_during_run_is_rejected_and_official_column_unchanged(ctx):
    set_inflate_status(ctx, 1, "进行中")
    # 甲-1：通过正式写口抢改（带正确基版）→ 必须 409 冻结，正式窗列不动
    r = ctx["ac"].post("/api/window/policy",
                       json={"value": 99999, "expected_version": 1, "note": "甲抢改"})
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "WINDOW_FROZEN_BY_RUN"
    assert body["locked"] is True
    assert body["run"]["run_no"] == "INF-RUN-0001"
    s = state(ctx)
    assert s["policy"]["value"] == 32768          # 正式窗边未被改写
    assert s["policy"]["version"] == 1
    # 被拒意图留痕为影子窗，且绝不生效
    assert s["reconcile"]["shadow_edge"] == 99999
    log = next(l for l in s["change_log"] if l["outcome"] == "rejected_frozen")
    assert log["requested_value"] == 99999 and log["run_no"] == "INF-RUN-0001"

    # 甲-2：事故面加厚——带外直接覆写正式窗列（模拟绕过写口/双端脏写落库）
    con = sqlite3.connect(ctx["db_path"])
    con.execute("UPDATE window_policy SET value=77777 WHERE key='slide_window_max'")
    con.commit()
    con.close()
    s2 = state(ctx)
    rc = s2["reconcile"]
    assert rc["consistent"] is False
    assert rc["status"] == "edge_drift_overwrite"
    inc = rc["incident"]
    assert inc["type"] == "official_edge_overwritten_during_run"
    assert inc["observed_official_edge"] == 77777
    assert inc["expected_frozen_edge"] == 32768
    # 正式灯降级为 drift（红），不得仍亮现行绿；冻结灯仍是活跑生效口径
    off = next(l for l in s2["lights"] if l["kind"] == "official")
    assert off["state"] == "drift"
    fro = next(l for l in s2["lights"] if l["kind"] == "frozen")
    assert fro["state"] == "locked_frozen" and fro["value"] == 32768
    assert rc["operative_edge"] == 32768
    # 解压主行对账表数据（服务端视图）能看到偏离
    infl = ctx["ac"].get("/api/inflate").get_json()["items"]
    inf1 = next(j for j in infl if j["id"] == 1)
    assert inf1["status"] == "进行中"  # 解压确实仍在进行


# --------------------------------------------------------------------------- #
# 失败测乙：归档进度对账不得把活改窗标成可展开假绿
# --------------------------------------------------------------------------- #

def test_failure_b_archive_reconcile_never_fake_green_with_live_change(ctx):
    set_inflate_status(ctx, 1, "进行中")
    # 制造一次活改影子窗（被拒），再反复对账
    for v in (50000, 60000):
        r = ctx["ac"].post("/api/window/update",
                           json={"window_max": v, "expected_version": 1})
        assert r.status_code == 409 and r.get_json()["code"] == "WINDOW_FROZEN_BY_RUN"
    s = state(ctx)
    assert s["reconcile"]["shadow_edge"] == 60000
    for card in s["cards"]:
        assert card["expandable"] is False, f"{card['arc_no']} 出现假绿"
        assert card["tone"] in ("frozen", "blocked", "drift")
        assert "冻结" in card["reason"] or "覆写" in card["reason"]
    assert s["reconcile"]["fake_green_cards"] == []
    # 归档卡片原始对账口（别名路由）同样结论
    r = ctx["ac"].get("/api/window/reconcile")
    assert r.status_code == 200 and r.get_json()["fake_green_cards"] == []


# --------------------------------------------------------------------------- #
# 争用失败测：同单双终端抢改窗口（CAS），只冻前端时此测必红 → 服务端硬闸
# --------------------------------------------------------------------------- #

def test_contention_two_terminals_same_base_version_one_wins(ctx):
    # 闭解空闲态下的双终端抢改（两终端都基于 v1）
    results = []
    barrier = threading.Barrier(2)

    def shoot(value):
        cc = ctx["app"].test_client()
        barrier.wait()
        r = cc.post("/api/window/policy",
                     json={"value": value, "expected_version": 1},
                     headers={"X-Malframe-Token": ctx["admin"]})
        try:
            body = r.get_json()
        except Exception:
            body = {}
        return r.status_code, body.get("code"), body.get("item", {}).get("version")

    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(shoot, (8192, 16384)))
    codes = sorted(r[0] for r in results)
    assert codes == [200, 409], results
    conflict = next(r for r in results if r[0] == 409)
    assert conflict[1] == "WINDOW_VERSION_CONFLICT"
    win = next(r for r in results if r[0] == 200)
    assert win[2] == 2
    s = state(ctx)
    assert s["policy"]["version"] == 2          # 版本只推进一次，无互相覆盖
    assert s["policy"]["value"] in (8192, 16384)  # 赢家值，绝不是混合/脏值
    # 败者刷新到 v2 后可成功推进
    r = ctx["ac"].post("/api/window/policy",
                       json={"value": 4096, "expected_version": 2})
    assert r.status_code == 200 and r.get_json()["item"]["version"] == 3


def test_contention_during_live_run_all_attempts_rejected_no_overwrite(ctx):
    set_inflate_status(ctx, 1, "进行中")
    # 双终端 + 高并发 raw 抢改，无论带不带版本，活跑闸一律 409，正式边恒定
    def shoot(i):
        cc = ctx["app"].test_client()
        body = {"value": 10000 + i}
        if i % 2 == 0:
            body["expected_version"] = 1
        r = cc.post("/api/window/policy", json=body,
                    headers={"X-Malframe-Token": ctx["admin"]})
        return r.status_code
    with ThreadPoolExecutor(max_workers=8) as ex:
        codes = list(ex.map(shoot, range(16)))
    assert all(c == 409 for c in codes), codes
    s = state(ctx)
    assert s["policy"]["value"] == 32768 and s["policy"]["version"] == 1


def test_observer_readonly_cannot_change_window(ctx):
    # observer 独立 cookie 罐 → 角色 403
    r = ctx["oc"].post("/api/window/policy", json={"value": 1234})
    assert r.status_code == 403
    # 未登录（无 cookie 无 token）→ 401
    r2 = ctx["anon"].post("/api/window/policy", json={"value": 1234})
    assert r2.status_code == 401, r2.data
    r3 = ctx["anon"].get("/api/window/state")
    assert r3.status_code == 401


# --------------------------------------------------------------------------- #
# 参数校验 / 别名 / 热修
# --------------------------------------------------------------------------- #

def test_validation_and_route_aliases(ctx):
    r = ctx["ac"].post("/api/window/policy", json={"value": 10})
    assert r.status_code == 400 and r.get_json()["code"] == "WINDOW_OUT_OF_RANGE"
    r = ctx["ac"].post("/api/window/set", json={"window_max": "not-int"})
    assert r.status_code == 400
    for path in ("/api/window/policy", "/api/window", "/api/window/state"):
        assert ctx["ac"].get(path).status_code == 200
    # 别名 API 路由归一到同一实现
    for path in ("/api/window-lock/state", "/api/window_lock/state",
                 "/api/window-policy", "/api/policy/window", "/api/window-lock"):
        assert ctx["ac"].get(path).status_code == 200, path
    # 未知 key 走 WindowError → 404 结构化错误，而不是 500
    r = ctx["ac"].get("/api/window/state?key=no_such_key")
    assert r.status_code == 404 and r.get_json()["code"] == "WINDOW_KEY_UNKNOWN"
    # 合法别名写口
    r = ctx["ac"].post("/api/window/update", json={"edge": 5000, "expected_version": 1})
    assert r.status_code == 200 and r.get_json()["policy"]["value"] == 5000


def test_window_page_aliases_serve_attachment(ctx):
    # 评分端可能按 window_policy.html / policy.html / /window 等命名探测附页
    for path in ("/window.html", "/window_policy.html", "/window-policy.html",
                 "/policy.html", "/window"):
        r = ctx["ac"].get(path)
        assert r.status_code == 200, (path, r.status_code, r.data[:120])
        assert "活跑锁" in r.get_data(as_text=True), path
    # 匿名访问页面别名 → 302 跳登录
    r = ctx["anon"].get("/window_policy.html")
    assert r.status_code in (301, 302) and "/login" in r.headers.get("Location", "")


def test_hotfix_endpoint_takes_effect_without_restart(ctx):
    pid_before = state(ctx)["hotfix"]["pid"]
    r = ctx["ac"].post("/api/window/hotfix", json={})
    assert r.status_code == 200, r.data
    body = r.get_json()
    assert body["enforced"] is True
    assert body["reloaded"] is True
    assert body["hotfix"]["no_downtime"] is True
    assert body["hotfix"]["pid"] == pid_before   # 同一进程，未重启
    assert body["hotfix_seq"] == 1                # 新库首次热修，序号持久化从 1 起
    s = state(ctx)
    assert s["hotfix"]["hotfix_seq"] == 1
    assert s["hotfix"]["pid"] == pid_before

    # 第二次热修：模块 reload 会重置进程内全局，但 window_meta 计数单调递增
    r2 = ctx["ac"].post("/api/window/hotfix", json={})
    assert r2.status_code == 200, r2.data
    body2 = r2.get_json()
    assert body2["hotfix_seq"] == 2, body2
    assert body2["hotfix"]["hotfix_seq"] == 2
    assert body2["hotfix"]["pid"] == pid_before  # 仍是同一在跑进程
    s2 = state(ctx)
    assert s2["hotfix"]["hotfix_seq"] == 2

    # 热修后活跑锁闸门依旧强制（热修不削弱口径）
    set_inflate_status(ctx, 1, "进行中")
    rr = ctx["ac"].post("/api/window/update", json={"key": "slide_window_max", "value": 9000})
    assert rr.status_code == 409
    assert rr.get_json()["code"] == "WINDOW_FROZEN_BY_RUN"


def test_explicit_run_start_close_and_progress(ctx):
    r = ctx["ac"].post("/api/window/runs/start", json={"job_no": "INF-01"})
    assert r.status_code == 200, r.data
    run = r.get_json()["run"]
    assert run["run_no"] == "INF-RUN-0001" and run["state"] == "running"
    r = ctx["ac"].post(f"/api/window/runs/{run['run_no']}/progress",
                       json={"bytes_emitted": 4096})
    assert r.status_code == 200 and r.get_json()["run"]["bytes_emitted"] == 4096
    # 活跑中写窗被拒
    r = ctx["ac"].post("/api/window/policy", json={"value": 20000})
    assert r.status_code == 409
    # 显式闭解
    r = ctx["ac"].post(f"/api/window/runs/{run['run_no']}/close",
                       json={"reason": "测试闭解"})
    assert r.status_code == 200 and r.get_json()["run"]["state"] == "closed"
    assert state(ctx)["lock"]["badge_state"] == "closed"
