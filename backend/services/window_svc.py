# -*- coding: utf-8 -*-
"""窗口策略 · 活跑锁 / 窗冻结 / 对账（malframe-03）。

口径（选定后不再改口）：
- 正式窗边只有一条现行值：``window_policy`` 中每个 key 一行，``version`` 为 CAS 修订号。
- 任一解压活跑（``inflate_job.status == '进行中'`` 或 ``window_run.state == 'running'``）
  存在期间，该 key 的窗口参数一律拒绝写入（HTTP 409 / WINDOW_FROZEN_BY_RUN），
  活跑启动时把当时的正式窗边冻结进 ``window_run.frozen_value``。
- 活跑期间任何改窗尝试只落 ``window_change_log``（outcome=rejected_frozen），
  其 requested_value 只是“活改影子窗”，永远不会成为正式窗边。
- 活跑结束（状态离开“进行中”或显式 close）后，锁释放，三页统一收敛到
  ``window_policy`` 的现行值；被拒的活改意图不会自动补点亮改窗。
- 并发改窗走 ``expected_version`` CAS：同基版双终端只有一个成功，另一个收
  WINDOW_VERSION_CONFLICT（争用红），必须刷新窗边后重试。
- 对账把“正式窗边 / 活跑冻结窗 / 影子窗”三方摆在一起；活跑中正式窗边被
  带外覆写时判 edge_drift_overwrite，归档卡片一律不得给可展开假绿。

所有状态都在 SQLite 与请求路径内实时读取，策略落库即对在跑的 Waitress 进程
生效，无需停服重启（不停服热修）。
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

from db import DB_PATH, connect, now_iso


def _process_started_iso() -> str:
    """优先从 /proc 读真实进程启动时刻（模块 reload 也不会变）；失败回退导入时刻。"""
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    boot = int(line.split()[1])
                    break
            else:
                raise OSError("no btime")
        with open("/proc/self/stat", "r", encoding="utf-8") as f:
            stat = f.read()
        # comm 可能含空格/括号，取最后一个 ')' 之后的字段
        rest = stat[stat.rfind(")") + 2:].split()
        start_ticks = int(rest[19])  # field 22 starttime，相对于字段3起的索引 19
        hz = os.sysconf(os.sysconf_names["SC_CLK_TCK"]) or 100
        ts = datetime.fromtimestamp(boot + start_ticks / hz, tz=timezone.utc).astimezone()
        return ts.isoformat(timespec="seconds")
    except Exception:
        return _PROCESS_STARTED_FALLBACK


_PROCESS_STARTED_FALLBACK = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

DEFAULT_KEY = "slide_window_max"
DEFAULT_LABEL = "滑窗上限"
DEFAULT_UNIT = "字节"
DEFAULT_VALUE = 32768          # 与 DEFLATE 滑窗量级一致的默认正式窗边
MIN_VALUE = 256
MAX_VALUE = 1_048_576

# 活跑状态（页面中文状态词）
RUNNING_STATUS = "进行中"
# 视为“解闭”的 inflate_job 目标状态（离开进行中即闭解）
CLOSED_STATUSES = ("已完成", "已封", "已签发", "失败", "截断", "坏魔数", "越界",
                   "草稿", "试解", "试用", "待开", "待验", "待展", "正式")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS window_policy(
  key TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  value INTEGER NOT NULL,
  unit TEXT NOT NULL DEFAULT '字节',
  min_value INTEGER NOT NULL,
  max_value INTEGER NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  updated_by TEXT,
  updated_at TEXT,
  note TEXT
);

CREATE TABLE IF NOT EXISTS window_run(
  run_no TEXT PRIMARY KEY,
  job_id INTEGER,
  job_no TEXT,
  key TEXT NOT NULL,
  state TEXT NOT NULL,              -- running | closed
  frozen_value INTEGER NOT NULL,
  frozen_version INTEGER NOT NULL,
  bytes_emitted INTEGER NOT NULL DEFAULT 0,
  actor TEXT,
  started_at TEXT,
  closed_at TEXT,
  close_reason TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS window_change_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT,
  requested_value INTEGER,
  base_version INTEGER,
  outcome TEXT,                     -- applied | rejected_frozen | conflict | invalid
  reason_code TEXT,
  reason TEXT,
  run_no TEXT,
  official_before INTEGER,
  official_after INTEGER,
  actor TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS window_meta(
  key TEXT PRIMARY KEY,
  value TEXT
);
"""

# 进程内写串行锁：Waitress 8 线程下把“读-判-写”压成临界区；
# SQLite BEGIN IMMEDIATE + CAS 再兜住跨进程/带外并发。
_WRITE_LOCK = threading.RLock()
_PROCESS_STARTED_AT = _process_started_iso()
_HOTFIX_SEQ = 0
_HOTFIX_LOCK = threading.Lock()


class WindowError(Exception):
    """带 HTTP 状态与结构化载荷的窗口策略错误。"""

    def __init__(self, status: int, code: str, message: str, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.payload = payload or {}


# --------------------------------------------------------------------------- #
# 基础存储
# --------------------------------------------------------------------------- #

def ensure_window_tables() -> None:
    with connect() as conn:
        conn.executescript(_SCHEMA)
        # 幂等播种默认正式窗边；INSERT OR IGNORE 绝不覆盖已存在的现行值
        conn.execute(
            "INSERT OR IGNORE INTO window_policy(key,label,value,unit,min_value,max_value,version,"
            "updated_by,updated_at,note) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (DEFAULT_KEY, DEFAULT_LABEL, DEFAULT_VALUE, DEFAULT_UNIT, MIN_VALUE, MAX_VALUE,
             1, "seeder", now_iso(), "默认滑窗上限（正式窗边）"),
        )
        conn.commit()


def ensure_default_policy() -> dict[str, Any]:
    """幂等播种默认正式窗边并返回该行（已存在则原样返回，绝不覆盖）。"""
    ensure_window_tables()
    return get_policy(DEFAULT_KEY)


def _coerce_value(raw: Any) -> int:
    if isinstance(raw, bool):
        raise WindowError(400, "WINDOW_INVALID", "滑窗上限必须是整数字节数")
    if isinstance(raw, int):
        v = raw
    elif isinstance(raw, float):
        if not float(raw).is_integer():
            raise WindowError(400, "WINDOW_INVALID", "滑窗上限必须是整数字节数")
        v = int(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise WindowError(400, "WINDOW_INVALID", "滑窗上限不能为空")
        try:
            v = int(float(s)) if ("." in s) else int(s)
        except ValueError:
            raise WindowError(400, "WINDOW_INVALID", f"滑窗上限不是合法整数: {raw}")
    else:
        raise WindowError(400, "WINDOW_INVALID", "滑窗上限必须是整数字节数")
    if v < MIN_VALUE or v > MAX_VALUE:
        raise WindowError(
            400, "WINDOW_OUT_OF_RANGE",
            f"滑窗上限须在 {MIN_VALUE}~{MAX_VALUE} 字节之间，收到 {v}",
            {"min_value": MIN_VALUE, "max_value": MAX_VALUE, "requested_value": v},
        )
    return v


def get_policy(key: str = DEFAULT_KEY) -> dict[str, Any]:
    ensure_window_tables()
    with connect() as conn:
        row = conn.execute("SELECT * FROM window_policy WHERE key=?", (key,)).fetchone()
    if not row:
        if key == DEFAULT_KEY:
            return ensure_default_policy()
        raise WindowError(404, "WINDOW_KEY_UNKNOWN", f"未知窗口键: {key}")
    return dict(row)


def list_policy() -> list[dict[str, Any]]:
    ensure_window_tables()
    with connect() as conn:
        rows = conn.execute("SELECT * FROM window_policy ORDER BY key").fetchall()
    return [dict(r) for r in rows]


def _log_change(conn: sqlite3.Connection, **kw: Any) -> None:
    conn.execute(
        "INSERT INTO window_change_log(key,requested_value,base_version,outcome,reason_code,"
        "reason,run_no,official_before,official_after,actor,created_at) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?)",
        (
            kw.get("key", DEFAULT_KEY), kw.get("requested_value"), kw.get("base_version"),
            kw.get("outcome"), kw.get("reason_code"), kw.get("reason"), kw.get("run_no"),
            kw.get("official_before"), kw.get("official_after"), kw.get("actor"), now_iso(),
        ),
    )


def recent_changes(limit: int = 20) -> list[dict[str, Any]]:
    ensure_window_tables()
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM window_change_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# 窗口元数据（跨模块 reload / 跨进程保留的单调计数器）
# --------------------------------------------------------------------------- #

def meta_get_int(name: str, default: int = 0) -> int:
    ensure_window_tables()
    with connect() as conn:
        row = conn.execute("SELECT value FROM window_meta WHERE key=?", (name,)).fetchone()
    try:
        return int(row["value"]) if row and row["value"] is not None else default
    except (TypeError, ValueError):
        return default


def meta_incr_int(name: str) -> int:
    """原子自增并返回新值（UPSERT，SQLite 单写者保证不丢计数）。"""
    ensure_window_tables()
    with connect() as conn:
        conn.execute(
            "INSERT INTO window_meta(key, value) VALUES (?, '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
            (name,),
        )
        conn.commit()
        row = conn.execute("SELECT value FROM window_meta WHERE key=?", (name,)).fetchone()
    return int(row["value"]) if row else 1


# --------------------------------------------------------------------------- #
# 活跑注册表（与 inflate_job 状态双向收敛）
# --------------------------------------------------------------------------- #

def _run_no_for_job(job_id: int) -> str:
    return f"INF-RUN-{int(job_id):04d}"


def _active_run_conn(conn: sqlite3.Connection, key: str = DEFAULT_KEY) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM window_run WHERE key=? AND state='running' ORDER BY started_at DESC LIMIT 1",
        (key,),
    ).fetchone()
    return dict(row) if row else None


def active_run(key: str = DEFAULT_KEY) -> dict[str, Any] | None:
    ensure_window_tables()
    with connect() as conn:
        return _active_run_conn(conn, key)


def latest_closed_run(key: str = DEFAULT_KEY) -> dict[str, Any] | None:
    ensure_window_tables()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM window_run WHERE key=? AND state='closed' ORDER BY closed_at DESC, rowid DESC LIMIT 1",
            (key,),
        ).fetchone()
    return dict(row) if row else None


def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    ensure_window_tables()
    with connect() as conn:
        rows = conn.execute("SELECT * FROM window_run ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def start_run(payload: dict[str, Any] | None = None, actor: str = "system") -> dict[str, Any]:
    """显式开活跑；也供状态钩子在 inflate_job 置“进行中”时调用。"""
    payload = payload or {}
    key = str(payload.get("key") or DEFAULT_KEY)
    job_id = payload.get("job_id")
    job_no = str(payload.get("job_no") or "")
    if job_id in (None, "") and job_no:
        with connect() as conn:
            row = conn.execute("SELECT id, job_no FROM inflate_job WHERE job_no=?", (job_no,)).fetchone()
        if row:
            job_id = row["id"]
            job_no = row["job_no"]
    job_id_int = int(job_id) if job_id not in (None, "") else None
    run_no = str(payload.get("run_no") or (_run_no_for_job(job_id_int) if job_id_int else f"INF-RUN-{int(time.time())}"))

    with _WRITE_LOCK:
        ensure_window_tables()  # 内部已幂等播种默认政策行
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = _active_run_conn(conn, key)
            if existing:
                conn.commit()
                return existing  # 已有活跑，幂等返回
            pol = conn.execute("SELECT * FROM window_policy WHERE key=?", (key,)).fetchone()
            if pol is None:
                # 理论不可达（ensure 已播种）；兜底在事务内补默认行
                conn.execute(
                    "INSERT INTO window_policy(key,label,value,unit,min_value,max_value,version,"
                    "updated_by,updated_at,note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (key, DEFAULT_LABEL, DEFAULT_VALUE, DEFAULT_UNIT, MIN_VALUE, MAX_VALUE, 1,
                     "seeder", now_iso(), "默认滑窗上限（正式窗边）"),
                )
                pol = conn.execute("SELECT * FROM window_policy WHERE key=?", (key,)).fetchone()
            ts = now_iso()
            # 同一 job 的旧 run 行（曾闭解后再次活跑）→ 复用该行重新冻结
            old = conn.execute("SELECT * FROM window_run WHERE run_no=?", (run_no,)).fetchone()
            if old:
                conn.execute(
                    "UPDATE window_run SET job_id=?, job_no=?, state='running', frozen_value=?, "
                    "frozen_version=?, bytes_emitted=0, actor=?, started_at=?, closed_at=NULL, "
                    "close_reason=NULL, updated_at=? WHERE run_no=?",
                    (job_id_int, job_no or (old["job_no"] or ""), int(pol["value"]), int(pol["version"]),
                     actor, ts, ts, run_no),
                )
            else:
                conn.execute(
                    "INSERT INTO window_run(run_no,job_id,job_no,key,state,frozen_value,"
                    "frozen_version,bytes_emitted,actor,started_at,closed_at,close_reason,"
                    "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_no, job_id_int, job_no, key, "running", int(pol["value"]), int(pol["version"]),
                     0, actor, ts, None, None, ts, ts),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return active_run(key) or {}


def close_run(run_no: str = "", reason: str = "闭解", actor: str = "system") -> dict[str, Any]:
    with _WRITE_LOCK:
        ensure_window_tables()
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            if run_no:
                row = conn.execute("SELECT * FROM window_run WHERE run_no=?", (run_no,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM window_run WHERE state='running' ORDER BY started_at DESC LIMIT 1"
                ).fetchone()
            if not row:
                conn.commit()
                return {}
            ts = now_iso()
            conn.execute(
                "UPDATE window_run SET state='closed', closed_at=?, close_reason=?, updated_at=? WHERE run_no=?",
                (ts, reason, ts, row["run_no"]),
            )
            conn.commit()
            closed = conn.execute("SELECT * FROM window_run WHERE run_no=?", (row["run_no"],)).fetchone()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return dict(closed) if closed else {}


def progress_run(run_no: str, bytes_emitted: int) -> dict[str, Any]:
    """INF-RUN 吐字节进度（仅记录，不参与窗边判定）。"""
    try:
        n = int(bytes_emitted)
    except (TypeError, ValueError):
        raise WindowError(400, "WINDOW_INVALID", "bytes_emitted 必须是整数")
    ensure_window_tables()
    with connect() as conn:
        row = conn.execute("SELECT * FROM window_run WHERE run_no=?", (run_no,)).fetchone()
        if not row:
            raise WindowError(404, "RUN_NOT_FOUND", f"活跑单不存在: {run_no}")
        conn.execute(
            "UPDATE window_run SET bytes_emitted=?, updated_at=? WHERE run_no=?",
            (max(0, n), now_iso(), run_no),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM window_run WHERE run_no=?", (run_no,)).fetchone()
    return dict(row)


def close_run_for_job(job_id: int, reason: str = "闭解", actor: str = "system") -> dict[str, Any] | None:
    """只关闭与指定 inflate_job 关联的活跑行，绝不连带关闭别的单。"""
    if job_id is None:
        return None
    with _WRITE_LOCK:
        ensure_window_tables()
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM window_run WHERE job_id=? AND state='running' ORDER BY rowid DESC LIMIT 1",
                (int(job_id),),
            ).fetchone()
            if not row:
                conn.commit()
                return None
            ts = now_iso()
            conn.execute(
                "UPDATE window_run SET state='closed', closed_at=?, close_reason=?, updated_at=? WHERE run_no=?",
                (ts, reason, ts, row["run_no"]),
            )
            conn.commit()
            closed = conn.execute("SELECT * FROM window_run WHERE run_no=?", (row["run_no"],)).fetchone()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return dict(closed) if closed else None


def sync_job(job: dict[str, Any], actor: str = "system") -> dict[str, Any] | None:
    """inflate_job 写入/状态变更钩子：状态机驱动活跑锁的开与闭。"""
    if not job:
        return None
    status = str(job.get("status") or "")
    job_id = job.get("id")
    job_no = str(job.get("job_no") or "")
    if status == RUNNING_STATUS:
        return start_run({"job_id": job_id, "job_no": job_no}, actor=actor or job.get("actor") or "system")
    # 任何离开“进行中”的状态都视为该单闭解；只关本单关联的活跑
    if job_id is not None:
        return close_run_for_job(int(job_id), reason=f"inflate_job->{status}",
                                actor=actor or "system")
    return None


# --------------------------------------------------------------------------- #
# 写窗（锁 + CAS 争用控制）
# --------------------------------------------------------------------------- #

def _extract_value(payload: dict[str, Any]) -> Any:
    for k in ("value", "window_max", "window_limit", "max_window", "slide_max",
              "edge", "official_edge", "window", "limit", "max", "window_size"):
        if k in payload and payload[k] not in (None, ""):
            return payload[k]
    raise WindowError(400, "WINDOW_INVALID", "缺少窗口参数（滑窗上限 value/window_max）")


def _extract_expected_version(payload: dict[str, Any]) -> int | None:
    for k in ("expected_version", "base_version", "if_version", "version", "rev", "revision"):
        if k in payload and payload[k] not in (None, ""):
            try:
                return int(payload[k])
            except (TypeError, ValueError):
                raise WindowError(400, "WINDOW_INVALID", f"版本号不是整数: {payload[k]!r}")
    return None


def write_policy(payload: dict[str, Any], actor: str = "dispatcher") -> dict[str, Any]:
    """改正式窗边。活跑中 409 冻结；基版不符 409 争用；成功才推进 version。"""
    payload = payload or {}
    key = str(payload.get("key") or DEFAULT_KEY)
    requested = _coerce_value(_extract_value(payload))
    expected = _extract_expected_version(payload)
    note = str(payload.get("note") or "")[:200]
    actor = actor or "dispatcher"

    with _WRITE_LOCK:
        ensure_window_tables()
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            pol = conn.execute("SELECT * FROM window_policy WHERE key=?", (key,)).fetchone()
            if not pol:
                conn.execute(
                    "INSERT INTO window_policy(key,label,value,unit,min_value,max_value,version,"
                    "updated_by,updated_at,note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (key, DEFAULT_LABEL, DEFAULT_VALUE, DEFAULT_UNIT, MIN_VALUE, MAX_VALUE, 1,
                     "seeder", now_iso(), "默认滑窗上限（正式窗边）"),
                )
                pol = conn.execute("SELECT * FROM window_policy WHERE key=?", (key,)).fetchone()

            run = _active_run_conn(conn, key)
            before = int(pol["value"])
            base_ver = int(pol["version"])

            # 1) 活跑冻结闸：优先级高于 CAS —— 活跑中任何改窗都拒绝，正式窗边不动。
            if run:
                _log_change(
                    conn, key=key, requested_value=requested, base_version=expected,
                    outcome="rejected_frozen", reason_code="WINDOW_FROZEN_BY_RUN",
                    reason=f"解压活跑 {run['run_no']} 进行中，滑窗已冻结为 {run['frozen_value']}"
                           f"（v{run['frozen_version']}）；闭解前禁止改窗",
                    run_no=run["run_no"], official_before=before, official_after=before, actor=actor,
                )
                conn.commit()
                state = state_bundle(key=key)
                raise WindowError(
                    409, "WINDOW_FROZEN_BY_RUN",
                    f"解压活跑 {run['run_no']} 仍在吐字节，窗口已冻结；闭解前禁止改窗",
                    {"locked": True, "code": "WINDOW_FROZEN_BY_RUN", "run": state["lock"]["run"],
                     "policy": state["policy"], "lock": state["lock"], "state": state,
                     "rejected": {"requested_value": requested, "reason": state["lock"]["reject_reason"]}},
                )

            # 2) CAS 版本闸：双终端同基版抢改，只有一个能落正式窗边。
            if expected is not None and expected != base_ver:
                _log_change(
                    conn, key=key, requested_value=requested, base_version=expected,
                    outcome="conflict", reason_code="WINDOW_VERSION_CONFLICT",
                    reason=f"窗边版本已推进到 v{base_ver}（当前值 {before}），提交基于 v{expected}；请刷新后重试",
                    run_no=None, official_before=before, official_after=before, actor=actor,
                )
                conn.commit()
                state = state_bundle(key=key)
                raise WindowError(
                    409, "WINDOW_VERSION_CONFLICT",
                    f"窗口已被另一终端改写（当前 v{base_ver}={before}），请刷新窗边后再提交",
                    {"locked": False, "code": "WINDOW_VERSION_CONFLICT",
                     "policy": state["policy"], "state": state,
                     "conflict": {"expected_version": expected, "current_version": base_ver,
                                  "current_value": before, "requested_value": requested}},
                )

            ts = now_iso()
            cur = conn.execute(
                "UPDATE window_policy SET value=?, version=version+1, updated_by=?, updated_at=?, note=? "
                "WHERE key=? AND version=?",
                (requested, actor, ts, note, key, base_ver),
            )
            if cur.rowcount != 1:
                # 极端并发下 CAS 语句未命中（事务内理论上已被写锁串行化，兜底）
                conn.commit()
                state = state_bundle(key=key)
                raise WindowError(409, "WINDOW_VERSION_CONFLICT", "窗口版本争用，写入未生效，请刷新重试",
                                  {"policy": state["policy"], "state": state})
            new_ver = base_ver + 1
            _log_change(
                conn, key=key, requested_value=requested, base_version=expected if expected is not None else base_ver,
                outcome="applied", reason_code="WINDOW_APPLIED", reason="正式窗边已更新（不停服热修即时生效）",
                run_no=None, official_before=before, official_after=requested, actor=actor,
            )
            conn.commit()
        except WindowError:
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    policy = get_policy(key)
    return {"ok": True, "item": policy, "policy": policy, "state": state_bundle(key=key)}


# --------------------------------------------------------------------------- #
# 对账：正式窗 / 冻结窗 / 影子窗 / 归档卡片
# --------------------------------------------------------------------------- #

def _status_progress(status: str) -> int:
    s = str(status or "")
    if s in ("已完成", "正式", "已封", "已签发"):
        return 100
    if s in ("进行中",):
        return 60
    if s in ("待展", "待验", "待开"):
        return 25
    if s in ("试解", "试用"):
        return 15
    if s in ("失败", "截断", "坏魔数", "越界"):
        return 0
    return 5  # 草稿等


def archive_cards(key: str = DEFAULT_KEY, pol: dict[str, Any] | None = None,
                  run: dict[str, Any] | None = None, shadow: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """归档进度卡片：可展开态由对账结果服务端裁定，前端不得自行刷绿。"""
    pol = pol or get_policy(key)
    run = run if run is not None else active_run(key)
    with connect() as conn:
        arcs = conn.execute(
            "SELECT a.*, j.status AS job_status, j.job_no AS j_job_no, j.id AS job_id "
            "FROM archive_expand a LEFT JOIN inflate_job j ON j.job_no = a.job_no "
            "ORDER BY a.id DESC LIMIT 50"
        ).fetchall()
    cards: list[dict[str, Any]] = []
    for r in arcs:
        a = dict(r)
        job_no = str(a.get("job_no") or a.get("j_job_no") or "")
        job_id = a.get("job_id")
        card_run = None
        if job_id is not None:
            card_run = _find_run_by_job(job_id, key)
        if card_run is None and run and (not job_no or run.get("job_no") in (None, "", job_no)):
            card_run = run

        linked_live = bool(card_run and card_run.get("state") == "running")
        # 全局活跑锁存在且卡片链路无法排除关联时，同样按冻结口径处理（单链台）
        global_live = bool(run)
        locked_by_run = linked_live or (global_live and not card_run)

        frozen_edge = int(card_run["frozen_value"]) if card_run and card_run.get("frozen_value") is not None else None
        official_edge = int(pol["value"])
        drift = bool(linked_live and frozen_edge is not None and official_edge != frozen_edge)

        if locked_by_run or drift:
            expandable = False
            tone = "blocked" if not drift else "drift"
            if drift:
                reason = (f"对账不一致：正式窗边 {official_edge} 与活跑 {card_run['run_no']} "
                          f"冻结窗 {frozen_edge} 偏离，疑似正式窗列被覆写；归档展开挂起，不得假绿")
                basis = "drift"
            else:
                rn = card_run["run_no"] if card_run else (run["run_no"] if run else "INF-RUN")
                fv = frozen_edge if frozen_edge is not None else int(run["frozen_value"]) if run else official_edge
                reason = (f"上游解压活跑 {rn} 进行中，窗口按冻结边 {fv} 口径；"
                          f"活改窗（影子 {shadow.get('value') if shadow else '—'}）不得作为展开依据，闭解后收敛现行")
                basis = "frozen"
            badge = "不可展开"
        else:
            expandable = True
            tone = "ok"
            basis = "current"
            edge = official_edge
            reason = f"解压已闭/无活跑锁，归档按现行正式窗边 v{pol['version']}={official_edge} 推进"
            badge = "可展开"

        cards.append({
            "arc_no": a.get("arc_no"),
            "id": a.get("id"),
            "job_no": job_no,
            "arc_status": a.get("status"),
            "job_status": a.get("job_status") or "",
            "inner_count": a.get("inner_count"),
            "depth": a.get("depth"),
            "progress_pct": _status_progress(a.get("status")),
            "expandable": expandable,
            "tone": tone,
            "badge": badge,
            "basis": basis,                 # frozen | current | drift
            "window_edge": frozen_edge if basis == "frozen" else (official_edge if basis == "current" else official_edge),
            "frozen_edge": frozen_edge,
            "official_edge": official_edge,
            "linked_run": card_run["run_no"] if card_run else (run["run_no"] if run else None),
            "reason": reason,
        })
    return cards


def _find_run_by_job(job_id: int, key: str = DEFAULT_KEY) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM window_run WHERE key=? AND job_id=? ORDER BY rowid DESC LIMIT 1", (key, int(job_id))
        ).fetchone()
    return dict(row) if row else None


def reconcile(key: str = DEFAULT_KEY) -> dict[str, Any]:
    """三方对账 + 现行灯裁定。"""
    pol = get_policy(key)
    run = active_run(key)
    closed = latest_closed_run(key)
    logs = recent_changes(30)
    shadow = None
    for lg in logs:
        if lg.get("outcome") == "rejected_frozen" and lg.get("key") == key and lg.get("requested_value") is not None:
            # 只把“最近一次活跑期间被拒的改窗意图”当作影子窗候选
            if run and lg.get("run_no") == run.get("run_no"):
                shadow = {
                    "value": lg["requested_value"],
                    "log_id": lg["id"],
                    "run_no": lg.get("run_no"),
                    "actor": lg.get("actor"),
                    "created_at": lg.get("created_at"),
                    "applied": False,
                    "label": "活改影子窗（已拒绝·非正规）",
                }
                break

    official_edge = int(pol["value"])
    frozen_edge = int(run["frozen_value"]) if run else (int(closed["frozen_value"]) if closed else None)
    mismatches: list[dict[str, Any]] = []
    incident = None

    if run:
        if official_edge != int(run["frozen_value"]) or int(pol["version"]) != int(run["frozen_version"]):
            incident = {
                "type": "official_edge_overwritten_during_run",
                "title": "正式窗列在解压活跑中被覆写",
                "run_no": run["run_no"],
                "expected_frozen_edge": int(run["frozen_value"]),
                "observed_official_edge": official_edge,
                "frozen_version": int(run["frozen_version"]),
                "official_version": int(pol["version"]),
                "detail": "活跑冻结窗与正式窗边不一致；带外覆写/越权写入已被对账捕获，三页按拒因挂起",
            }
            mismatches.append({"kind": "edge_drift", "frozen": int(run["frozen_value"]),
                              "official": official_edge, "run_no": run["run_no"]})
            status = "edge_drift_overwrite"
            consistent = False
        else:
            status = "frozen_ok"
            consistent = True
    else:
        status = "closed_current" if closed else "idle_current"
        consistent = True

    # 现行灯：同一 key 只有一盏“现行”灯。活跑一致时正式窗=冻结窗，official 为 current；
    # 检测到带外覆写时 official 灯降级为 drift（红），活跑冻结灯才是本阶段生效口径；
    # 影子窗永远是 shadow_rejected，绝不当现行。闭解后 official 恢复为唯一 current。
    official_state = "drift" if incident else "current"
    operative_edge = int(run["frozen_value"]) if run else official_edge
    operative_basis = "frozen" if run else "current"
    lights = [{
        "key": key,
        "kind": "official",
        "state": official_state,
        "label": (f"正式窗边 · {pol['label']}" + ("（已被覆写·与冻结窗偏离）" if incident else "")),
        "value": official_edge,
        "version": int(pol["version"]),
        "unit": pol.get("unit") or DEFAULT_UNIT,
    }]
    if run:
        lights.append({
            "key": key,
            "kind": "frozen",
            "state": "locked_frozen",
            "label": f"活跑冻结窗 · {run['run_no']}（本阶段生效）",
            "value": int(run["frozen_value"]),
            "version": int(run["frozen_version"]),
            "unit": pol.get("unit") or DEFAULT_UNIT,
        })
    if shadow:
        lights.append({
            "key": key,
            "kind": "shadow",
            "state": "shadow_rejected",
            "label": shadow["label"],
            "value": shadow["value"],
            "version": None,
            "unit": pol.get("unit") or DEFAULT_UNIT,
        })

    cards = archive_cards(key, pol=pol, run=run, shadow=shadow)
    fake_green = [c for c in cards if c.get("expandable") and (run or incident)]
    return {
        "key": key,
        "consistent": consistent,
        "status": status,
        "official_edge": official_edge,
        "frozen_edge": frozen_edge,
        "operative_edge": operative_edge,
        "operative_basis": operative_basis,
        "shadow_edge": shadow["value"] if shadow else None,
        "mismatches": mismatches,
        "incident": incident,
        "lights": lights,
        "shadow": shadow,
        "cards": cards,
        "fake_green_cards": [c["arc_no"] for c in fake_green],
        "checked_at": now_iso(),
    }


def lock_view(key: str = DEFAULT_KEY) -> dict[str, Any]:
    pol = get_policy(key)
    run = active_run(key)
    closed = latest_closed_run(key)
    if run:
        badge_state = "live"
        badge = "活跑锁"
        freeze_label = "窗冻结"
        reject_reason = (
            f"解压活跑 {run['run_no']}（关联 {run.get('job_no') or '—'}）进行中，仍在吐字节"
            f"（已吐 {int(run.get('bytes_emitted') or 0)} 字节）；滑窗上限冻结为 "
            f"{run['frozen_value']} {pol.get('unit') or DEFAULT_UNIT}（v{run['frozen_version']}），"
            "闭解前禁止改窗；双终端抢改由版本 CAS 裁定"
        )
        can_edit = False
        locked = True
    else:
        badge_state = "closed" if closed else "idle"
        badge = "已闭" if closed else "无活跑"
        freeze_label = "窗已解闭" if closed else "无冻结"
        reject_reason = ""
        can_edit = True
        locked = False
    return {
        "locked": locked,
        "can_edit": can_edit,
        "badge_state": badge_state,      # live | closed | idle —— 活跑徽/已闭徽互斥的唯一裁定字段
        "badge": badge,
        "freeze_label": freeze_label,
        "reason_code": "WINDOW_FROZEN_BY_RUN" if locked else "",
        "reject_reason": reject_reason,
        "run": run,
        "last_closed": closed,
        "rule": "活跑中读冻结窗拒因；闭解后三页收敛现行；活跑徽与已闭徽不同写",
    }


def hotfix_view() -> dict[str, Any]:
    seq = meta_get_int("hotfix_seq", 0)
    return {
        "channel": "live",
        "no_downtime": True,
        "label": "不停服热修",
        "indicator": "热修在线 · 窗口策略落库即生效 · 在跑进程无需停服重启",
        "process_started_at": _PROCESS_STARTED_AT,
        "server_time": now_iso(),
        "pid": os.getpid(),
        "hotfix_seq": seq,
        "enforcement_version": "malframe-03-window-lock-v1",
        "reload_supported": True,
    }


def apply_hotfix(actor: str = "dispatcher") -> dict[str, Any]:
    """不停服热修自检：重载窗口策略模块并重建表结构，进程不重启。

    热修序号持久化在 window_meta，reload 模块不会把计数清零；
    重载前后 os.getpid() 不变，作为“同一在跑进程、未停服”的证据。
    """
    ensure_window_tables()
    reloaded = False
    try:
        mod = importlib.import_module(__name__)
        importlib.reload(mod)
        mod.ensure_window_tables()
        reloaded = True
        seq = mod.meta_incr_int("hotfix_seq")
        hotfix = mod.hotfix_view()
        mod._HOTFIX_SEQ = seq
    except Exception:
        # 重载失败不应影响在跑服务；请求路径本就实时读库，口径不依赖模块缓存
        seq = meta_incr_int("hotfix_seq")
        hotfix = hotfix_view()
    return {"ok": True, "hotfix": hotfix, "hotfix_seq": seq, "reloaded": reloaded,
            "applied_by": actor, "enforced": True,
            "message": "不停服热修已生效：活跑锁/CAS/对账规则在当前进程内重载就绪"}


def state_bundle(key: str = DEFAULT_KEY) -> dict[str, Any]:
    """三页共用的单一状态口。"""
    ensure_window_tables()
    pol = get_policy(key)
    lock = lock_view(key)
    recon = reconcile(key)
    return {
        "ok": True,
        "service": "window_policy",
        "title": "窗口策略附页",
        "key": key,
        "policy": pol,
        # 多别名，方便不同调用方取正式窗边
        "window_max": int(pol["value"]),
        "official_edge": int(pol["value"]),
        "version": int(pol["version"]),
        "lock": lock,
        "reconcile": recon,
        "cards": recon["cards"],
        "lights": recon["lights"],
        "hotfix": hotfix_view(),
        "change_log": recent_changes(15),
        "runs": list_runs(20),
    }
