"""M8 应急借水单 SQLite 表结构（借水单台账、邻渠配额、配额占用明细）。

表名沿用 ``hyd_`` 前缀，主键与唯一约束承担幂等语义：
- ``hyd_borrow_orders.hyd_application_id`` 是客户端申请单号（幂等键）；
- ``hyd_borrow_reservations`` 对 ``(hyd_application_id, sluice_id)`` 建唯一约束，
  同一份申请超时重试不会重复占用邻渠配额。
"""

from __future__ import annotations

from typing import Tuple

HYD_BORROW_SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS hyd_borrow_orders (
        hyd_application_id TEXT PRIMARY KEY,
        hyd_order_id TEXT NOT NULL UNIQUE,
        hyd_issued_at TEXT NOT NULL,
        hyd_home_canal TEXT NOT NULL,
        hyd_query_text TEXT NOT NULL DEFAULT '',
        hyd_at TEXT NOT NULL,
        hyd_shift_id TEXT NOT NULL DEFAULT '',
        hyd_user_id TEXT NOT NULL DEFAULT '',
        hyd_requested_gap REAL NOT NULL,
        hyd_status_code TEXT NOT NULL,
        hyd_outcome_code TEXT NOT NULL,
        hyd_plan_scope TEXT NOT NULL,
        hyd_degraded INTEGER NOT NULL DEFAULT 0,
        hyd_degrade_reason TEXT NOT NULL DEFAULT '',
        hyd_home_capacity REAL NOT NULL DEFAULT 0,
        hyd_home_supply REAL NOT NULL DEFAULT 0,
        hyd_neighbor_available REAL NOT NULL DEFAULT 0,
        hyd_borrow_supply REAL NOT NULL DEFAULT 0,
        hyd_actual_supply REAL NOT NULL DEFAULT 0,
        hyd_unmet_gap REAL NOT NULL DEFAULT 0,
        hyd_source_receipt_id TEXT NOT NULL DEFAULT '',
        hyd_source_outcome TEXT NOT NULL DEFAULT '',
        hyd_recommendation_json TEXT NOT NULL DEFAULT '{}',
        hyd_gate_lines_json TEXT NOT NULL DEFAULT '[]',
        hyd_quota_snapshot_json TEXT NOT NULL DEFAULT '[]',
        hyd_retry_count INTEGER NOT NULL DEFAULT 0,
        hyd_created_seq INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hyd_borrow_quota (
        hyd_canal_branch TEXT NOT NULL,
        hyd_shift_id TEXT NOT NULL DEFAULT '',
        hyd_lendable_volume REAL NOT NULL,
        hyd_max_gates INTEGER NOT NULL DEFAULT 0,
        hyd_note TEXT NOT NULL DEFAULT '',
        hyd_quota_source TEXT NOT NULL DEFAULT 'request',
        hyd_updated_at TEXT NOT NULL,
        PRIMARY KEY (hyd_canal_branch, hyd_shift_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hyd_borrow_reservations (
        hyd_reservation_id TEXT PRIMARY KEY,
        hyd_application_id TEXT NOT NULL,
        hyd_order_id TEXT NOT NULL,
        hyd_canal_branch TEXT NOT NULL,
        hyd_shift_id TEXT NOT NULL DEFAULT '',
        sluice_id TEXT NOT NULL,
        hyd_gate_capacity REAL NOT NULL,
        hyd_reserved_volume REAL NOT NULL,
        hyd_created_at TEXT NOT NULL,
        UNIQUE (hyd_application_id, sluice_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hyd_borrow_res_canal ON hyd_borrow_reservations (hyd_canal_branch, hyd_shift_id)",
    "CREATE INDEX IF NOT EXISTS idx_hyd_borrow_order_seq ON hyd_borrow_orders (hyd_created_seq)",
    "CREATE INDEX IF NOT EXISTS idx_hyd_borrow_quota_canal ON hyd_borrow_quota (hyd_canal_branch)",
)
