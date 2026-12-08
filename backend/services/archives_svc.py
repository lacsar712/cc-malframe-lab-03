# -*- coding: utf-8 -*-
"""畸形字节流对抗编解码台 · 归档展开。"""
from __future__ import annotations
from typing import Any
from db import audit, connect, now_iso
from services.policy import validate_status


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM archive_expand ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM archive_expand WHERE id=?", (item_id,)).fetchone()
    return dict(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", "草稿")
    data.setdefault("note", "")
    for key in ['arc_no', 'job_no', 'inner_count', 'depth']:
        if data.get(key) in (None, ""):
            raise ValueError(f"{key}不能为空")
    if "inner_count" in data and "inner_count" != "fixture_path":
        try:
            if data["inner_count"] not in ("", None):
                data["inner_count"] = float(data["inner_count"])
        except (TypeError, ValueError):
            pass
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    data["actor"] = actor or "system"
    # 归档行窗边以解压主行冻结窗为唯一口径；客户端传值只作对账线索，不盖过冻结戳
    client_window = data.pop("window_limit", None)
    cols = ['arc_no', 'job_no', 'inner_count', 'depth', 'status', 'note', 'actor', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    ph = ", ".join("?" for _ in cols)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT window_limit, window_frozen, status FROM inflate_job WHERE job_no=? ORDER BY id DESC LIMIT 1",
            (data.get("job_no"),),
        ).fetchone()
        if job and int(job["window_frozen"] or 0) == 1:
            frozen_limit = int(job["window_limit"])
        else:
            formal = conn.execute(
                "SELECT window_limit FROM window_policy WHERE is_formal=1 ORDER BY id LIMIT 1"
            ).fetchone()
            frozen_limit = int(formal["window_limit"]) if formal else None
        # 客户端若显式给了窗边，保留为申报值参与对账；否则与冻结窗一致
        try:
            claimed = int(client_window) if client_window not in (None, "") else frozen_limit
        except (TypeError, ValueError):
            claimed = frozen_limit
        cur = conn.execute(
            "INSERT INTO archive_expand (" + ", ".join(cols) +
            ", window_limit, frozen_window_limit) VALUES (" + ph + ", ?, ?)",
            values + [claimed, frozen_limit],
        )
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("archive_expand", item_id, "create",
          f"归档展开写入（申报窗={claimed} 冻结窗={frozen_limit}）", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    validate_status("archive_expand", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    with connect() as conn:
        conn.execute(
            "UPDATE archive_expand SET status=?, updated_at=? WHERE id=?",
            (status, now_iso(), item_id),
        )
        conn.commit()
    audit("archive_expand", item_id, "status", str(old.get("status")) + " -> " + status, actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


def summarize() -> dict[str, Any]:
    rows = list_items(500)
    by: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "未知")
        by[st] = by.get(st, 0) + 1
    rec = reconcile()
    return {
        "title": "归档展开",
        "total": len(rows),
        "by_status": by,
        "progress_card": rec["progress_card"],
        "red_count": sum(1 for r in rec["archive_reconcile"] if r["severity"] == "red"),
    }


def reconcile() -> dict[str, Any]:
    """归档进度对账：唯一读法是解压主行冻结窗。

    可展开(expandable)仅当归档申报窗 == 该 job_no 活跑行冻结窗；活改的影子窗/现行正式窗
    都不参与判定，避免把活改刷成“可展开”假绿。
    """
    from services.window_svc import formal_window, pending_shadow
    with connect() as conn:
        arcs = conn.execute(
            "SELECT * FROM archive_expand ORDER BY id DESC LIMIT 500"
        ).fetchall()
        jobs = {
            r["job_no"]: dict(r)
            for r in conn.execute(
                "SELECT job_no, status, window_limit, window_frozen, frozen_at_version"
                " FROM inflate_job ORDER BY id"
            ).fetchall()
        }
        formal = formal_window(conn)
        shadow = pending_shadow(conn)
    formal_limit = int(formal["window_limit"])
    shadow_limit = int(shadow["window_limit"]) if shadow else None
    out_rows: list[dict[str, Any]] = []
    red = 0
    expandable = 0
    for r in arcs:
        arc = dict(r)
        job = jobs.get(arc["job_no"])
        frozen_limit = int(arc["frozen_window_limit"]) if arc.get("frozen_window_limit") is not None else (
            int(job["window_limit"]) if job and job.get("window_limit") is not None else formal_limit
        )
        claimed = arc.get("window_limit")
        claimed = int(claimed) if claimed is not None else frozen_limit
        match_frozen = claimed == frozen_limit
        is_expandable = bool(match_frozen)
        if is_expandable:
            expandable += 1
        else:
            red += 1
        out_rows.append({
            "arc_no": arc["arc_no"],
            "job_no": arc["job_no"],
            "status": arc["status"],
            "claimed_window_limit": claimed,
            "frozen_window_limit": frozen_limit,
            "effective_window_limit": frozen_limit,
            "formal_window_limit": formal_limit,
            "shadow_window_limit": shadow_limit,
            "job_lock_state": ("live" if job and job.get("status") == "进行中" else "closed"),
            "match_frozen": match_frozen,
            "expandable": is_expandable,
            "severity": "green" if is_expandable else "red",
        })
    return {
        "title": "归档进度对账（冻结窗唯一口径）",
        "archive_reconcile": out_rows,
        "progress_card": {
            "total": len(out_rows),
            "expandable": expandable,
            "red": red,
            "formal_window_limit": formal_limit,
            "shadow_window_limit": shadow_limit,
            "convention": "expandable 仅按 inflate_job 冻结窗判定，影子窗不参与",
        },
    }


def page_bundle() -> dict[str, Any]:
    return {
        "service": "archives_svc",
        "title": "归档展开",
        "table": "archive_expand",
        "summary": summarize(),
        "note": "归档展开写口服务本工序；下游联读走 mal_gate。",
        "key_field": "arc_no",
    }

def arch_check_01() -> str:
    """值班核对 1：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对1|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_02() -> str:
    """值班核对 2：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对2|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_03() -> str:
    """值班核对 3：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对3|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_04() -> str:
    """值班核对 4：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对4|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_05() -> str:
    """值班核对 5：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对5|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_06() -> str:
    """值班核对 6：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对6|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_07() -> str:
    """值班核对 7：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对7|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_08() -> str:
    """值班核对 8：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对8|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_09() -> str:
    """值班核对 9：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对9|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_10() -> str:
    """值班核对 10：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对10|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_11() -> str:
    """值班核对 11：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对11|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_12() -> str:
    """值班核对 12：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对12|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_13() -> str:
    """值班核对 13：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对13|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_14() -> str:
    """值班核对 14：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对14|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_15() -> str:
    """值班核对 15：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对15|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_16() -> str:
    """值班核对 16：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对16|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_17() -> str:
    """值班核对 17：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对17|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_18() -> str:
    """值班核对 18：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对18|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_19() -> str:
    """值班核对 19：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对19|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_20() -> str:
    """值班核对 20：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对20|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_21() -> str:
    """值班核对 21：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对21|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_22() -> str:
    """值班核对 22：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对22|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_23() -> str:
    """值班核对 23：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对23|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_24() -> str:
    """值班核对 24：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对24|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def arch_check_25() -> str:
    """值班核对 25：归档展开与编解码链对照。"""
    s = summarize()
    return "归档展开|核对25|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))


def arch_bundle() -> list[str]:
    return [fn() for fn in [arch_check_01, arch_check_02, arch_check_03, arch_check_04, arch_check_05, arch_check_06, arch_check_07, arch_check_08, arch_check_09, arch_check_10, arch_check_11, arch_check_12, arch_check_13, arch_check_14, arch_check_15, arch_check_16, arch_check_17, arch_check_18, arch_check_19, arch_check_20, arch_check_21, arch_check_22, arch_check_23, arch_check_24, arch_check_25]]

