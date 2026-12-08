# -*- coding: utf-8 -*-
"""滑窗策略服务 · 活跑锁 / 冻结窗 / 影子窗收口。

口径（下游唯一读法）：
- 解压活跑（status='进行中'）期间，正式窗 window_policy 一行只读；任何覆写请求在
  BEGIN IMMEDIATE 事务内联查 inflate_job 活跑行后拒绝（HTTP 409），正式窗列零变更。
- 活跑期间的改窗意图只落 window_shadow（影子窗，is_formal=0），不得当正式。
- 解压主行建单/进入活跑时把当时正式窗快照进 inflate_job.window_limit 并置 window_frozen=1。
- 闭解（status 离开进行中）后才允许把影子窗提升为正式，提升走版本号乐观锁：
  base_version 与当前正式 version 不一致即 409，双终端抢改只有一方能赢。
"""
from __future__ import annotations
from typing import Any

from db import DEFAULT_WINDOW_LIMIT, RUNNING_STATUSES, audit, connect, now_iso

# 热修版本号：仅在 reload 后于同进程内变化，供存活态探针证明“非停服生效”
HOTFIX_REVISION = 2026120801

LOCK_ERROR = "活跑锁：解压进行中禁止改窗口参数"
VERSION_ERROR = "窗口版本已漂移：正式窗边已被其它终端更新，请刷新后重试"
WINDOW_MIN, WINDOW_MAX = 1, 4096


class WindowLocked(RuntimeError):
    """活跑锁拦截，路由层映射为 409。"""


class VersionConflict(RuntimeError):
    """乐观版本冲突，路由层映射为 409。"""


def _coerce_limit(value: Any) -> int:
    try:
        limit = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("window_limit 必须是整数")
    if not (WINDOW_MIN <= limit <= WINDOW_MAX):
        raise ValueError(f"window_limit 须在 {WINDOW_MIN}~{WINDOW_MAX} 之间")
    return limit


def formal_window(conn=None) -> dict[str, Any]:
    own = conn is not None
    conn = conn or connect()
    try:
        row = conn.execute(
            "SELECT * FROM window_policy WHERE is_formal=1 ORDER BY id LIMIT 1"
        ).fetchone()
        if not row:
            return {"id": None, "window_limit": DEFAULT_WINDOW_LIMIT, "is_formal": 1,
                    "version": 1, "note": "", "actor": "system"}
        return dict(row)
    finally:
        if not own:
            conn.close()


def pending_shadow(conn=None) -> dict[str, Any] | None:
    own = conn is not None
    conn = conn or connect()
    try:
        row = conn.execute(
            "SELECT * FROM window_shadow WHERE state='pending' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None
    finally:
        if not own:
            conn.close()


def active_jobs(conn=None) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in RUNNING_STATUSES)
    own = conn is not None
    conn = conn or connect()
    try:
        rows = conn.execute(
            f"SELECT id, job_no, status, window_limit, window_frozen, frozen_at_version"
            f" FROM inflate_job WHERE status IN ({placeholders}) ORDER BY id",
            RUNNING_STATUSES,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if not own:
            conn.close()


def is_locked(conn=None) -> bool:
    return bool(active_jobs(conn))


def lock_bundle(conn=None) -> dict[str, Any]:
    jobs = active_jobs(conn)
    return {
        "locked": bool(jobs),
        "reason": "inflate_running" if jobs else "idle",
        "running_jobs": [{"id": j["id"], "job_no": j["job_no"],
                          "window_limit": j["window_limit"]} for j in jobs],
    }


def state_bundle() -> dict[str, Any]:
    with connect() as conn:
        formal = formal_window(conn)
        shadow = pending_shadow(conn)
        lock = lock_bundle(conn)
    formal_out = {k: formal[k] for k in ("id", "window_limit", "version", "actor", "note")}
    formal_out["is_formal"] = 1
    shadow_out = None
    if shadow:
        shadow_out = {k: shadow.get(k) for k in
                      ("id", "window_limit", "base_version", "state", "is_formal", "actor")}
    return {
        "formal": formal_out,
        "shadow": shadow_out,
        "lock": lock,
        "hotfix_revision": HOTFIX_REVISION,
        "read_convention": (
            "活跑读冻结窗(inflate_job.window_limit)；闭解后才允许提升影子窗改读新窗集合"
        ),
        "hot_patch": "no-restart",
    }


def propose_window(window_limit: Any, actor: str, base_version: Any = None) -> dict[str, Any]:
    """活改意图：活跑期只入影子列；闲时直写正式窗也走同一把锁判断。"""
    limit = _coerce_limit(window_limit)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        formal = formal_window(conn)
        if base_version not in (None, "") and int(base_version) != int(formal["version"]):
            conn.execute("ROLLBACK")
            raise VersionConflict(VERSION_ERROR)
        locked = is_locked(conn)
        ts = now_iso()
        if locked:
            # 活跑：意图只落影子，绝不动正式列
            cur = conn.execute(
                "INSERT INTO window_shadow(window_limit, base_version, state, is_formal, actor,"
                " created_at, updated_at) VALUES (?, ?, 'pending', 0, ?, ?, ?)",
                (limit, formal["version"], actor, ts, ts),
            )
            conn.commit()
            shadow_id = int(cur.lastrowid)
            audit("window_shadow", shadow_id, "propose",
                  f"活跑锁下影子窗意图 limit={limit} base=v{formal['version']}", actor)
            accepted = "shadow"
        else:
            # 闲时：直接形成新正式版本（等价于建影子后立即提升，同一事务）
            conn.execute("UPDATE window_policy SET is_formal=0 WHERE is_formal=1")
            cur = conn.execute(
                "INSERT INTO window_policy(window_limit, is_formal, version, note, actor,"
                " created_at, updated_at) VALUES (?, 1, ?, '闲时正式窗调整', ?, ?, ?)",
                (limit, int(formal["version"]) + 1, actor, ts, ts),
            )
            conn.execute(
                "INSERT INTO window_shadow(window_limit, base_version, state, is_formal, actor,"
                " created_at, updated_at) VALUES (?, ?, 'promoted', 1, ?, ?, ?)",
                (limit, formal["version"], actor, ts, ts),
            )
            conn.commit()
            shadow_id = int(cur.lastrowid)
            audit("window_policy", shadow_id, "formal_update",
                  f"闲时正式窗 {formal['window_limit']} -> {limit} v{formal['version'] + 1}", actor)
            accepted = "formal"
    out = state_bundle()
    out["accepted"] = accepted
    return out


def overwrite_formal(window_limit: Any, actor: str) -> dict[str, Any]:
    """直写正式窗边口：活跑期一律拒绝，确保半修（只冻前端）无机可乘。"""
    limit = _coerce_limit(window_limit)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if is_locked(conn):
            conn.execute("ROLLBACK")
            jobs = active_jobs(conn)
            audit("window_policy", 0, "reject",
                  f"活跑锁拒绝直写正式窗 limit={limit} jobs={[j['job_no'] for j in jobs]}", actor)
            raise WindowLocked(LOCK_ERROR)
        formal = formal_window(conn)
        ts = now_iso()
        conn.execute("UPDATE window_policy SET is_formal=0 WHERE is_formal=1")
        cur = conn.execute(
            "INSERT INTO window_policy(window_limit, is_formal, version, note, actor,"
            " created_at, updated_at) VALUES (?, 1, ?, '直写正式窗', ?, ?, ?)",
            (limit, int(formal["version"]) + 1, actor, ts, ts),
        )
        conn.commit()
        new_id = int(cur.lastrowid)
        audit("window_policy", new_id, "formal_overwrite",
              f"闲时直写正式窗 {formal['window_limit']} -> {limit}", actor)
    return state_bundle()


def promote_shadow(base_version: Any, actor: str) -> dict[str, Any]:
    """闭解后提升影子窗为正式：版本号乐观锁，双终端抢改偏了即失败。"""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # 同事务再查一次活跑，杜绝“检查通过后才起活跑”的窗口
        if is_locked(conn):
            conn.execute("ROLLBACK")
            raise WindowLocked(LOCK_ERROR)
        formal = formal_window(conn)
        try:
            base = int(base_version)
        except (TypeError, ValueError):
            conn.execute("ROLLBACK")
            raise ValueError("base_version 必须是整数")
        if base != int(formal["version"]):
            conn.execute("ROLLBACK")
            raise VersionConflict(VERSION_ERROR)
        shadow = pending_shadow(conn)
        if not shadow:
            conn.execute("ROLLBACK")
            raise ValueError("没有待提升的影子窗")
        ts = now_iso()
        conn.execute("UPDATE window_policy SET is_formal=0 WHERE is_formal=1")
        cur = conn.execute(
            "INSERT INTO window_policy(window_limit, is_formal, version, note, actor,"
            " created_at, updated_at) VALUES (?, 1, ?, '影子窗闭解提升', ?, ?, ?)",
            (int(shadow["window_limit"]), base + 1, actor, ts, ts),
        )
        conn.execute(
            "UPDATE window_shadow SET state='promoted', is_formal=1, updated_at=? WHERE id=?",
            (ts, shadow["id"]),
        )
        conn.commit()
        new_id = int(cur.lastrowid)
        audit("window_policy", new_id, "promote",
              f"闭解提升影子窗 limit={shadow['window_limit']} v{base}->v{base + 1}", actor)
    return state_bundle()


def freeze_snapshot_for_job(conn, job_no: str) -> dict[str, Any]:
    """建单/起活跑时调用：返回该活跑行应冻结的窗边口径。"""
    formal = formal_window(conn)
    return {
        "job_no": job_no,
        "window_limit": int(formal["window_limit"]),
        "frozen_at_version": int(formal["version"]),
    }
