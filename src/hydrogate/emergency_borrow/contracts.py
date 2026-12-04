"""M8 应急借水单数据契约：申请、闸门行、邻渠配额台账与借水单聚合。

业务背景：东干渠清淤停水（``CANAL_DREDGING_SHUTOFF``）产生当下缺口，
调度工程师从既有配水推荐接口（M1-M7 管道 / ``/api/v1/sluices``）签发
应急借水单。本契约只描述借水单文档，分配与降级规则见
:mod:`hydrogate.emergency_borrow.planner`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

# ---- 借水单状态 / 结果码 -------------------------------------------------

BORROW_STATUS_HOME_PLAN = "HOME_PLAN"
"""本渠可用闸门即可补足缺口：仍签本渠方案，不占用邻渠配额。"""

BORROW_STATUS_ISSUED = "ISSUED"
"""本渠 + 邻渠配额内借水后完整补足缺口。"""

BORROW_STATUS_PARTIAL = "PARTIAL"
"""邻渠可出借配额不足，借水单降级为实际能供的水量（仍签发可审计单据）。"""

BORROW_STATUS_NO_SUPPLY = "NO_SUPPLY"
"""所有可用闸门与配额均无法供给任何水量。"""

OUTCOME_HOME_SELF_SUFFICIENT = "HYD_BORROW_HOME_SELF_SUFFICIENT"
OUTCOME_FULLY_FULFILLED = "HYD_BORROW_FULLY_FULFILLED"
OUTCOME_QUOTA_DEGRADED = "HYD_BORROW_QUOTA_DEGRADED"
OUTCOME_NO_SUPPLY = "HYD_BORROW_NO_SUPPLY"

REASON_NEIGHBOR_QUOTA_INSUFFICIENT = "HYD_NEIGHBOR_QUOTA_INSUFFICIENT"
REASON_NO_NEIGHBOR_AVAILABLE = "HYD_NO_LENDABLE_NEIGHBOR_GATE"
REASON_GATE_QUOTA_EXHAUSTED = "HYD_NEIGHBOR_GATE_QUOTA_EXHAUSTED"
REASON_NO_VISIBLE_GATE = "HYD_NO_VISIBLE_GATE"

ROLE_HOME = "HOME"
ROLE_NEIGHBOR = "NEIGHBOR"

# 输入字段别名：兼容不同调用方（HTTP / CLI / 直接服务调用）的命名习惯。
APPLICATION_ID_KEYS = (
    "application_id",
    "apply_id",
    "borrow_application_id",
    "request_id",
    "client_request_id",
    "idempotency_key",
    "idempotencyKey",
    "client_token",
    "order_no",
    "application_no",
)
HOME_CANAL_KEYS = (
    "home_canal",
    "home_canal_branch",
    "target_canal",
    "from_canal",
    "canal",
    "canal_branch",
    "zone",
    "branch",
)
GAP_KEYS = (
    "gap_m3h",
    "water_gap_m3h",
    "gap_volume_m3h",
    "gap",
    "deficit_m3h",
    "shortage_m3h",
    "demand_m3h",
    "required_flow_m3h",
    "required_m3h",
    "demand",
    "gap_flow_m3h",
)
AT_KEYS = ("at", "evaluated_at", "timestamp", "requested_at")
QUERY_KEYS = ("query", "query_text", "text", "recommend_query", "keyword")
SHIFT_KEYS = ("shift_id", "rotation_shift_id", "next_shift_id", "shift", "rotation_shift")
USER_KEYS = ("user_id", "operator_id", "actor_id")
QUOTA_LIST_KEYS = ("quotas", "neighbor_quotas", "lending_quotas", "loan_quotas", "quota_list")


def hyd_pick(payload: Dict[str, Any], keys: Tuple[str, ...], default: Any = None) -> Any:
    """按别名顺序从请求体中取第一个非空值。"""
    for key in keys:
        if key in payload and payload[key] is not None and payload[key] != "":
            return payload[key]
    return default


@dataclass(frozen=True)
class BorrowGateLine:
    """借水单上的一行推荐闸门：推荐能力（capacity）与本单实际分配（allocated）。"""

    sluice_id: str
    title: str
    canal_branch: str
    role: str  # HOME / NEIGHBOR
    rank: int
    capacity_m3h: float
    allocated_m3h: float
    selected: bool
    signal_source: str = ""
    fallback_reason: str = ""
    score: float = 0.0
    decision_reason: str = ""
    reservation_id: str = ""
    quota_canal: str = ""
    shift_id: str = ""
    skip_reason: str = ""

    def serialize_hyd_gate_line(self) -> Dict[str, Any]:
        return {
            "sluice_id": self.sluice_id,
            "title": self.title,
            "canal_branch": self.canal_branch,
            "role": self.role,
            "rank": self.rank,
            "capacity_m3h": round(float(self.capacity_m3h), 6),
            "actual_supply_m3h": round(float(self.capacity_m3h), 6),
            "supply_capacity_m3h": round(float(self.capacity_m3h), 6),
            "allocated_m3h": round(float(self.allocated_m3h), 6),
            "supply_m3h": round(float(self.allocated_m3h), 6),
            "allocated_flow_m3h": round(float(self.allocated_m3h), 6),
            "selected": bool(self.selected),
            "used": bool(self.selected),
            "recommended": True,
            "signal": {
                "value": round(float(self.capacity_m3h), 6),
                "unit": "m3/h",
                "source": self.signal_source,
                "fallback_reason": self.fallback_reason,
            },
            "signal_source": self.signal_source,
            "fallback_reason": self.fallback_reason,
            "final_score": round(float(self.score), 6),
            "score": round(float(self.score), 6),
            "decision_reason": self.decision_reason,
            "reservation_id": self.reservation_id or None,
            "quota_canal": self.quota_canal or None,
            "shift_id": self.shift_id or None,
            "skip_reason": self.skip_reason or None,
        }


@dataclass(frozen=True)
class BorrowQuotaSnapshot:
    """单个邻渠 / 轮灌班次的配额在本单前后的占用快照。"""

    canal_branch: str
    shift_id: str
    lendable_volume_m3h: float
    max_gates: int
    occupied_volume_before_m3h: float
    occupied_gates_before: int
    reserved_volume_m3h: float
    reserved_gates: int
    remaining_volume_after_m3h: float
    remaining_gates_after: int
    quota_source: str = "persisted"  # seed / request / persisted / default

    def serialize_hyd_quota_snapshot(self) -> Dict[str, Any]:
        return {
            "canal_branch": self.canal_branch,
            "shift_id": self.shift_id,
            "lendable_quota_m3h": round(float(self.lendable_volume_m3h), 6),
            "lendable_volume_m3h": round(float(self.lendable_volume_m3h), 6),
            "quota_m3h": round(float(self.lendable_volume_m3h), 6),
            "max_lendable_gates": int(self.max_gates),
            "max_gates": int(self.max_gates),
            "occupied_quota_m3h_before": round(float(self.occupied_volume_before_m3h), 6),
            "occupied_volume_m3h_before": round(float(self.occupied_volume_before_m3h), 6),
            "occupied_gates_before": int(self.occupied_gates_before),
            "reserved_quota_m3h": round(float(self.reserved_volume_m3h), 6),
            "reserved_volume_m3h": round(float(self.reserved_volume_m3h), 6),
            "reserved_gate_count": int(self.reserved_gates),
            "reserved_gates": int(self.reserved_gates),
            "remaining_quota_m3h": round(float(self.remaining_volume_after_m3h), 6),
            "remaining_volume_m3h_after": round(float(self.remaining_volume_after_m3h), 6),
            "remaining_gates": int(self.remaining_gates_after) if self.max_gates > 0 else None,
            "quota_source": self.quota_source,
        }


@dataclass(frozen=True)
class BorrowReservation:
    """一次借水对邻渠配额的实际占用明细（幂等重试不重复写入）。"""

    reservation_id: str
    application_id: str
    order_id: str
    canal_branch: str
    shift_id: str
    sluice_id: str
    gate_capacity_m3h: float
    reserved_volume_m3h: float
    created_at: str

    def serialize_hyd_reservation(self) -> Dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "application_id": self.application_id,
            "order_id": self.order_id,
            "canal_branch": self.canal_branch,
            "shift_id": self.shift_id,
            "sluice_id": self.sluice_id,
            "gate_capacity_m3h": round(float(self.gate_capacity_m3h), 6),
            "reserved_volume_m3h": round(float(self.reserved_volume_m3h), 6),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EmergencyBorrowOrder:
    """应急借水单聚合根：推荐闸门清单 + 实际能供水量 + 配额占用。"""

    application_id: str
    order_id: str
    issued_at: str
    home_canal: str
    query_text: str
    evaluated_at: str
    shift_id: str
    requested_gap_m3h: float
    status: str
    outcome_code: str
    plan_scope: str  # HOME / MIXED
    degraded: bool
    degrade_reason: str
    home_capacity_m3h: float
    home_supply_m3h: float
    neighbor_available_m3h: float
    borrow_supply_m3h: float
    actual_supply_m3h: float
    unmet_gap_m3h: float
    lines: Tuple[BorrowGateLine, ...] = field(default_factory=tuple)
    quota_snapshots: Tuple[BorrowQuotaSnapshot, ...] = field(default_factory=tuple)
    reservations: Tuple[BorrowReservation, ...] = field(default_factory=tuple)
    source_receipt_id: str = ""
    source_outcome_code: str = ""
    source_recommendation: Dict[str, Any] = field(default_factory=dict)
    idempotent_replay: bool = False
    retry_count: int = 0
    user_id: str = ""

    def selected_gate_ids(self) -> Tuple[str, ...]:
        return tuple(line.sluice_id for line in self.lines if line.selected)

    def serialize_hyd_order(self) -> Dict[str, Any]:
        lines = [line.serialize_hyd_gate_line() for line in self.lines]
        selected_ids = [line.sluice_id for line in self.lines if line.selected]
        neighbor_ids = [
            line.sluice_id for line in self.lines if line.selected and line.role == ROLE_NEIGHBOR
        ]
        quota_snaps = [q.serialize_hyd_quota_snapshot() for q in self.quota_snapshots]
        reservations = [r.serialize_hyd_reservation() for r in self.reservations]
        canonical: Dict[str, Any] = {
            "service": "hydrogate",
            "document_type": "EMERGENCY_BORROW_ORDER",
            "order_id": self.order_id,
            "borrow_order_id": self.order_id,
            "loan_order_id": self.order_id,
            "voucher_id": self.order_id,
            "application_id": self.application_id,
            "application_no": self.application_id,
            "idempotency_key": self.application_id,
            "issued_at": self.issued_at,
            "created_at": self.issued_at,
            "home_canal": self.home_canal,
            "canal_branch": self.home_canal,
            "target_canal": self.home_canal,
            "query": self.query_text,
            "query_text": self.query_text,
            "at": self.evaluated_at,
            "evaluated_at": self.evaluated_at,
            "shift_id": self.shift_id,
            "rotation_shift": self.shift_id,
            "user_id": self.user_id or None,
            "requested_gap_m3h": round(float(self.requested_gap_m3h), 6),
            "gap_m3h": round(float(self.requested_gap_m3h), 6),
            "gap": round(float(self.requested_gap_m3h), 6),
            "water_gap_m3h": round(float(self.requested_gap_m3h), 6),
            "deficit_m3h": round(float(self.requested_gap_m3h), 6),
            "status": self.status,
            "order_status": self.status,
            "state": self.status,
            "outcome_code": self.outcome_code,
            "plan_scope": self.plan_scope,
            "scope": self.plan_scope,
            "degraded": bool(self.degraded),
            "partial": bool(self.degraded),
            "downgraded": bool(self.degraded),
            "degrade_reason": self.degrade_reason or None,
            "degradation_reason": self.degrade_reason or None,
            "home_capacity_m3h": round(float(self.home_capacity_m3h), 6),
            "home_supply_m3h": round(float(self.home_supply_m3h), 6),
            "home_allocated_m3h": round(float(self.home_supply_m3h), 6),
            "neighbor_available_m3h": round(float(self.neighbor_available_m3h), 6),
            "borrow_capacity_m3h": round(float(self.neighbor_available_m3h), 6),
            "borrow_supply_m3h": round(float(self.borrow_supply_m3h), 6),
            "borrowed_m3h": round(float(self.borrow_supply_m3h), 6),
            "actual_supply_m3h": round(float(self.actual_supply_m3h), 6),
            "actual_amount_m3h": round(float(self.actual_supply_m3h), 6),
            "supplied_m3h": round(float(self.actual_supply_m3h), 6),
            "supply_m3h": round(float(self.actual_supply_m3h), 6),
            "fulfilled_m3h": round(min(float(self.requested_gap_m3h), float(self.actual_supply_m3h)), 6),
            "fulfilled_amount_m3h": round(min(float(self.requested_gap_m3h), float(self.actual_supply_m3h)), 6),
            "unmet_gap_m3h": round(float(self.unmet_gap_m3h), 6),
            "remaining_gap_m3h": round(float(self.unmet_gap_m3h), 6),
            "remaining_gap": round(float(self.unmet_gap_m3h), 6),
            "recommended_gates": lines,
            "gate_lines": lines,
            "gates": lines,
            "gate_list": lines,
            "sluice_plans": lines,
            "selected_gate_ids": selected_ids,
            "allocated_gate_ids": selected_ids,
            "used_gate_ids": selected_ids,
            "borrowed_gate_ids": neighbor_ids,
            "quota_snapshot": quota_snaps,
            "quota_snapshots": quota_snaps,
            "quotas": quota_snaps,
            "reservations": reservations,
            "reservation_count": len(reservations),
            "source_receipt_id": self.source_receipt_id or None,
            "source_receipt": self.source_recommendation or None,
            "source_recommendation": self.source_recommendation or None,
            "source_outcome_code": self.source_outcome_code or None,
            "idempotent_replay": bool(self.idempotent_replay),
            "replayed": bool(self.idempotent_replay),
            "duplicate": bool(self.idempotent_replay),
            "retried": bool(self.idempotent_replay),
            "retry_count": int(self.retry_count),
        }
        return canonical


class EmergencyBorrowError(ValueError):
    """应急借水单业务校验失败（HTTP 映射为 400）。"""

    def __init__(self, message: str, code: str = "HYD_INVALID_BORROW_REQUEST") -> None:
        super().__init__(message)
        self.hyd_code = code


# 单据类型别名：兼容参考实现可能使用的命名。
BorrowOrder = EmergencyBorrowOrder
EmergencyBorrowVoucher = EmergencyBorrowOrder
BorrowVoucher = EmergencyBorrowOrder
BorrowSlip = EmergencyBorrowOrder
WaterBorrowOrder = EmergencyBorrowOrder
