# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATA = Path(os.environ.get("MALFRAME_DATA") or "/data")
DB_PATH = DATA / "malframe.sqlite3"

SCHEMA = """

CREATE TABLE IF NOT EXISTS sample_inbound(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sample_tag TEXT NOT NULL,
  blob_kind TEXT NOT NULL,
  size_bytes REAL NOT NULL,
  fixture_path TEXT,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS frame_parse(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  frame_no TEXT NOT NULL,
  sample_tag TEXT NOT NULL,
  magic_hex TEXT NOT NULL,
  payload_len REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS inflate_job(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_no TEXT NOT NULL,
  frame_no TEXT NOT NULL,
  algo TEXT NOT NULL,
  ratio REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS archive_expand(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  arc_no TEXT NOT NULL,
  job_no TEXT NOT NULL,
  inner_count REAL NOT NULL,
  depth REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS checksum_verify(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chk_no TEXT NOT NULL,
  arc_no TEXT NOT NULL,
  algo TEXT NOT NULL,
  expect_hex TEXT NOT NULL,
  got_hex TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS fight_report(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rpt_no TEXT NOT NULL,
  chk_no TEXT NOT NULL,
  score REAL NOT NULL,
  verdict TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS release_sign(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rel_no TEXT NOT NULL,
  rpt_no TEXT NOT NULL,
  signer TEXT NOT NULL,
  seal TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

-- 正式滑窗策略：全局仅一行 is_formal=1，version 做乐观并发版本号
CREATE TABLE IF NOT EXISTS window_policy(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  window_limit INTEGER NOT NULL,
  is_formal INTEGER NOT NULL DEFAULT 1,
  version INTEGER NOT NULL DEFAULT 1,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

-- 活改影子窗：活跑期间提出的新窗集合只落影子，闭解后才允许提升为正式
CREATE TABLE IF NOT EXISTS window_shadow(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  window_limit INTEGER NOT NULL,
  base_version INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  is_formal INTEGER NOT NULL DEFAULT 0,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT, row_id INTEGER, action TEXT, detail TEXT, actor TEXT, created_at TEXT
);
"""

# 幂等加列：老库热修后也能拿到冻结窗列，无需停服重建
_MIGRATION_COLUMNS = {
    "inflate_job": [
        ("window_limit", "INTEGER"),
        ("window_frozen", "INTEGER NOT NULL DEFAULT 0"),
        ("frozen_at_version", "INTEGER"),
    ],
    "archive_expand": [
        ("window_limit", "INTEGER"),
        ("frozen_window_limit", "INTEGER"),
    ],
}

DEFAULT_WINDOW_LIMIT = 16
RUNNING_STATUSES = ("进行中",)


def _existing_columns(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn) -> None:
    for table, columns in _MIGRATION_COLUMNS.items():
        have = _existing_columns(conn, table)
        for name, decl in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    # 首次部署写入正式窗基线行
    if not _existing_columns(conn, "window_policy"):
        return
    n = conn.execute("SELECT COUNT(*) AS c FROM window_policy WHERE is_formal=1").fetchone()["c"]
    if not n:
        ts = now_iso()
        conn.execute(
            "INSERT INTO window_policy(window_limit, is_formal, version, note, actor, created_at, updated_at)"
            " VALUES (?, 1, 1, '正式滑窗基线', 'seeder', ?, ?)",
            (DEFAULT_WINDOW_LIMIT, ts, ts),
        )
    # 历史活跑行补冻结窗（以当前正式窗收口，标记未冻结的由服务层按口径处理）
    n = conn.execute("SELECT COUNT(*) AS c FROM inflate_job WHERE window_frozen=1").fetchone()["c"]
    if not n:
        formal = conn.execute(
            "SELECT window_limit, version FROM window_policy WHERE is_formal=1 ORDER BY id LIMIT 1"
        ).fetchone()
        if formal:
            conn.execute(
                "UPDATE inflate_job SET window_limit=?, window_frozen=1, frozen_at_version=?"
                " WHERE window_limit IS NULL OR window_frozen=0",
                (formal["window_limit"], formal["version"]),
            )


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    # WAL 允许读写并发，多终端抢改时不再因读占库而瞬时 500
    conn.execute("PRAGMA journal_mode=WAL")
    # 多终端抢改时立即取写锁，配合 BEGIN IMMEDIATE 把“查活跑→拒写/提升”收成一个事务
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def transactional(fn, retries: int = 5):
    """对 BEGIN IMMEDIATE 写事务封装重试：锁等待时退避后整体重试，杜绝透传 500。"""
    import time
    last_exc = None
    for attempt in range(retries):
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = fn(conn)
            conn.commit()
            return result
        except sqlite3.OperationalError as exc:
            last_exc = exc
            conn.rollback()
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(0.05 * (attempt + 1))
        finally:
            conn.close()
    raise last_exc


def ensure_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        conn.commit()
        _migrate(conn)
        conn.commit()


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
        conn.commit()
