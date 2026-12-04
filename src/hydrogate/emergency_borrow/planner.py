"""应急借水分配纯逻辑：本渠优先、邻渠配额约束、不足降级。

该模块不接触数据库与 HTTP，便于单元测试与复用。核心不变量：

1. 先按配水推荐排名依次分配**本渠**可用闸门；本渠能力补足缺口时
   只签本渠方案（``HOME_PLAN``），绝不占用邻渠配额。
2. 本渠不足的剩余缺口才向邻渠借水；邻渠按推荐排名逐闸分配，
   同时受该渠 / 轮灌班次的可出借**水量配额**与**闸口数配额**约束。
3. 配额不足以覆盖剩余缺口时，借水单降级为实际能分配的水量
   （``PARTIAL`` + ``HYD_BORROW_QUOTA_DEGRADED``），而不是报错。
4. 每笔邻渠占用都生成一条配额占用明细，服务层以申请单号 + 闸口
   唯一约束保证超时重试同一份申请时不重复占用配额。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from hydrogate.emergency_borrow.contracts import (
    BORROW_STATUS_HOME_PLAN,
    BORROW_STATUS_ISSUED,
    BORROW_STATUS_NO_SUPPLY,
    BORROW_STATUS_PARTIAL,
    OUTCOME_FULLY_FULFILLED,
    OUTCOME_HOME_SELF_SUFFICIENT,
    OUTCOME_NO_SUPPLY,
    OUTCOME_QUOTA_DEGRADED,
    REASON_GATE_QUOTA_EXHAUSTED,
    REASON_NO_NEIGHBOR_AVAILABLE,
    REASON_NEIGHBOR_QUOTA_INSUFFICIENT,
    ROLE_HOME,
    ROLE_NEIGHBOR,
    BorrowGateLine,
    BorrowQuotaSnapshot,
)

HYD_VOL_EPS = 1e-6


@dataclass(frozen=True)
class CandidateGate:
    """参与借水分配的一个可用闸门（能力取换版后的标准 m3/h 信号）。"""

    sluice_id: str
    title: str
    canal_branch: str
    role: str
    rank: int
    capacity_m3h: float
    score: float = 0.0
    signal_source: str = ""
    fallback_reason: str = ""
    decision_reason: str = ""
    shift_id: str = ""


@dataclass
class QuotaState:
    """邻渠某一轮灌班次的可出借配额与已占用量（占用由预留台账汇总）。"""

    canal_branch: str
    shift_id: str
    lendable_volume_m3h: float
    max_gates: int = 0  # 0 表示不限制闸口数
    occupied_volume_before_m3h: float = 0.0
    occupied_gates_before: int = 0
    quota_source: str = "persisted"


@dataclass(frozen=True)
class PlannedReservation:
    """规划阶段产出的邻渠配额占用明细（服务层负责编号与落库）。"""

    canal_branch: str
    shift_id: str
    sluice_id: str
    gate_capacity_m3h: float
    reserved_volume_m3h: float


@dataclass
class BorrowPlan:
    """一次借水规划的结果：闸门行、配额快照、占用明细与汇总状态。"""

    status: str
    outcome_code: str
    plan_scope: str
    degraded: bool
    degrade_reason: str
    requested_gap_m3h: float
    home_capacity_m3h: float
    home_supply_m3h: float
    neighbor_available_m3h: float
    borrow_supply_m3h: float
    actual_supply_m3h: float
    unmet_gap_m3h: float
    lines: Tuple[BorrowGateLine, ...] = field(default_factory=tuple)
    quota_snapshots: Tuple[BorrowQuotaSnapshot, ...] = field(default_factory=tuple)
    reservations: Tuple[PlannedReservation, ...] = field(default_factory=tuple)
    neighbor_candidate_count: int = 0


def hyd_round6(value: float) -> float:
    return round(float(value) + 0.0, 6)


def hyd_build_borrow_order_id(application_id: str, home_canal: str) -> str:
    """由申请单号确定性派生借水单编号（同一申请重试得到同一单据）。"""
    seed = f"borrow-order|{home_canal}|{application_id}".encode("utf-8")
    return "BWR-" + hashlib.sha256(seed).hexdigest()[:12].upper()


def hyd_build_reservation_id(application_id: str, sluice_id: str) -> str:
    seed = f"borrow-reservation|{application_id}|{sluice_id}".encode("utf-8")
    return "RSV-" + hashlib.sha256(seed).hexdigest()[:12].upper()


def hyd_order_candidates(
    home_items: Sequence[CandidateGate],
    neighbor_items: Sequence[CandidateGate],
) -> List[CandidateGate]:
    """统一排序入口：本渠在前，邻渠按推荐排名；排名相同按闸门编号稳定。"""
    home_sorted = sorted(home_items, key=lambda g: (g.rank, g.sluice_id))
    neighbor_sorted = sorted(neighbor_items, key=lambda g: (g.rank, g.sluice_id))
    return list(home_sorted) + list(neighbor_sorted)


def hyd_plan_borrow_order(
    requested_gap_m3h: float,
    home_gates: Sequence[CandidateGate],
    neighbor_gates: Sequence[CandidateGate],
    quotas: Dict[Tuple[str, str], QuotaState],
    issued_at: str = "",
) -> BorrowPlan:
    """执行本渠优先、配额约束、不足降级的借水分配规划（纯函数）。"""
    gap = hyd_round6(requested_gap_m3h)
    if gap <= HYD_VOL_EPS:
        raise ValueError("HYD_INVALID_GAP: gap_m3h must be positive")

    home_capacity = hyd_round6(sum(max(0.0, g.capacity_m3h) for g in home_gates))
    neighbor_candidate_count = len(neighbor_gates)

    lines: List[BorrowGateLine] = []
    reservations: List[PlannedReservation] = []
    snapshots: Dict[Tuple[str, str], BorrowQuotaSnapshot] = {}
    quota_runtime: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for qkey, qstate in quotas.items():
        used_vol = 0.0
        used_gates: set[str] = set()
        quota_runtime[qkey] = {"used_vol": 0.0, "used_gates": used_gates}
        snapshots[qkey] = BorrowQuotaSnapshot(
            canal_branch=qstate.canal_branch,
            shift_id=qstate.shift_id,
            lendable_volume_m3h=qstate.lendable_volume_m3h,
            max_gates=qstate.max_gates,
            occupied_volume_before_m3h=qstate.occupied_volume_before_m3h,
            occupied_gates_before=qstate.occupied_gates_before,
            reserved_volume_m3h=0.0,
            reserved_gates=0,
            remaining_volume_after_m3h=max(0.0, qstate.lendable_volume_m3h - qstate.occupied_volume_before_m3h),
            remaining_gates_after=(
                max(0, qstate.max_gates - qstate.occupied_gates_before) if qstate.max_gates > 0 else 0
            ),
            quota_source=qstate.quota_source,
        )

    remaining_need = gap
    home_supply = 0.0
    borrow_supply = 0.0
    quota_binding = False
    gate_quota_binding = False
    saw_neighbor_quota = False

    # ---- 第一阶段：本渠可用闸门按推荐排名补足 ---------------------------
    for gate in sorted(home_gates, key=lambda g: (g.rank, g.sluice_id)):
        capacity = max(0.0, float(gate.capacity_m3h))
        if remaining_need <= HYD_VOL_EPS or capacity <= HYD_VOL_EPS:
            allocated = 0.0
            selected = False
            skip = "" if capacity > HYD_VOL_EPS else "HYD_GATE_ZERO_CAPACITY"
        else:
            allocated = hyd_round6(min(capacity, remaining_need))
            selected = allocated > HYD_VOL_EPS
            remaining_need = hyd_round6(remaining_need - allocated)
            home_supply = hyd_round6(home_supply + allocated)
            skip = ""
        lines.append(
            BorrowGateLine(
                sluice_id=gate.sluice_id,
                title=gate.title,
                canal_branch=gate.canal_branch,
                role=ROLE_HOME,
                rank=gate.rank,
                capacity_m3h=capacity,
                allocated_m3h=allocated,
                selected=selected,
                signal_source=gate.signal_source,
                fallback_reason=gate.fallback_reason,
                score=gate.score,
                decision_reason=gate.decision_reason or "HYD_HOME_RECOMMENDED",
                skip_reason=skip,
            )
        )

    home_covers = remaining_need <= HYD_VOL_EPS

    # ---- 第二阶段：邻渠配额内逐闸借水（仅在本渠不足时） -----------------
    if not home_covers:
        for gate in sorted(neighbor_gates, key=lambda g: (g.rank, g.sluice_id)):
            if remaining_need <= HYD_VOL_EPS:
                break
            capacity = max(0.0, float(gate.capacity_m3h))
            qkey = (gate.canal_branch, gate.shift_id)
            qstate = quotas.get(qkey)
            if qstate is None:
                # 未显式登记配额的邻渠：以该渠全部候选闸门能力为默认可出借配额。
                qstate = QuotaState(
                    canal_branch=gate.canal_branch,
                    shift_id=gate.shift_id,
                    lendable_volume_m3h=hyd_round6(
                        sum(max(0.0, g.capacity_m3h) for g in neighbor_gates if g.canal_branch == gate.canal_branch)
                    ),
                    max_gates=0,
                    quota_source="default",
                )
                quotas[qkey] = qstate
                quota_runtime[qkey] = {"used_vol": 0.0, "used_gates": set()}
                snapshots[qkey] = BorrowQuotaSnapshot(
                    canal_branch=qstate.canal_branch,
                    shift_id=qstate.shift_id,
                    lendable_volume_m3h=qstate.lendable_volume_m3h,
                    max_gates=0,
                    occupied_volume_before_m3h=0.0,
                    occupied_gates_before=0,
                    reserved_volume_m3h=0.0,
                    reserved_gates=0,
                    remaining_volume_after_m3h=qstate.lendable_volume_m3h,
                    remaining_gates_after=0,
                    quota_source="default",
                )

            saw_neighbor_quota = True
            rt = quota_runtime[qkey]
            vol_remaining = hyd_round6(
                qstate.lendable_volume_m3h
                - qstate.occupied_volume_before_m3h
                - rt["used_vol"]
            )
            gates_used_now = len(rt["used_gates"])
            gate_slots_remaining = (
                qstate.max_gates - qstate.occupied_gates_before - gates_used_now
                if qstate.max_gates > 0
                else 10**9
            )

            if capacity <= HYD_VOL_EPS:
                lines.append(_skipped_neighbor_line(gate, "HYD_GATE_ZERO_CAPACITY"))
                continue
            if vol_remaining <= HYD_VOL_EPS:
                quota_binding = True
                lines.append(_skipped_neighbor_line(gate, REASON_NEIGHBOR_QUOTA_INSUFFICIENT))
                continue
            if gate_slots_remaining <= 0:
                gate_quota_binding = True
                lines.append(_skipped_neighbor_line(gate, REASON_GATE_QUOTA_EXHAUSTED))
                continue

            allocated = hyd_round6(min(capacity, remaining_need, vol_remaining))
            if allocated <= HYD_VOL_EPS:
                quota_binding = True
                lines.append(_skipped_neighbor_line(gate, REASON_NEIGHBOR_QUOTA_INSUFFICIENT))
                continue

            rt["used_vol"] = hyd_round6(rt["used_vol"] + allocated)
            rt["used_gates"].add(gate.sluice_id)
            remaining_need = hyd_round6(remaining_need - allocated)
            borrow_supply = hyd_round6(borrow_supply + allocated)
            reservations.append(
                PlannedReservation(
                    canal_branch=gate.canal_branch,
                    shift_id=gate.shift_id,
                    sluice_id=gate.sluice_id,
                    gate_capacity_m3h=capacity,
                    reserved_volume_m3h=allocated,
                )
            )
            lines.append(
                BorrowGateLine(
                    sluice_id=gate.sluice_id,
                    title=gate.title,
                    canal_branch=gate.canal_branch,
                    role=ROLE_NEIGHBOR,
                    rank=gate.rank,
                    capacity_m3h=capacity,
                    allocated_m3h=allocated,
                    selected=True,
                    signal_source=gate.signal_source,
                    fallback_reason=gate.fallback_reason,
                    score=gate.score,
                    decision_reason=gate.decision_reason or "HYD_NEIGHBOR_QUOTA_ALLOCATED",
                    quota_canal=gate.canal_branch,
                    shift_id=gate.shift_id,
                )
            )

    # ---- 汇总配额快照（含本单占用后的余量） -----------------------------
    final_snapshots: List[BorrowQuotaSnapshot] = []
    for qkey, snap in snapshots.items():
        rt = quota_runtime.get(qkey, {"used_vol": 0.0, "used_gates": set()})
        qstate = quotas[qkey]
        reserved_vol = hyd_round6(rt["used_vol"])
        reserved_gates = len(rt["used_gates"])
        final_snapshots.append(
            BorrowQuotaSnapshot(
                canal_branch=snap.canal_branch,
                shift_id=snap.shift_id,
                lendable_volume_m3h=snap.lendable_volume_m3h,
                max_gates=snap.max_gates,
                occupied_volume_before_m3h=snap.occupied_volume_before_m3h,
                occupied_gates_before=snap.occupied_gates_before,
                reserved_volume_m3h=reserved_vol,
                reserved_gates=reserved_gates,
                remaining_volume_after_m3h=hyd_round6(
                    qstate.lendable_volume_m3h
                    - qstate.occupied_volume_before_m3h
                    - reserved_vol
                ),
                remaining_gates_after=(
                    max(0, qstate.max_gates - qstate.occupied_gates_before - reserved_gates)
                    if qstate.max_gates > 0
                    else 0
                ),
                quota_source=snap.quota_source,
            )
        )
    final_snapshots.sort(key=lambda s: (s.canal_branch, s.shift_id))

    actual_supply = hyd_round6(home_supply + borrow_supply)
    unmet = hyd_round6(max(0.0, gap - actual_supply))
    neighbor_available = hyd_round6(borrow_supply)  # 本次配额约束下实际可借/已分配水量

    # 降级原因识别：既看被配额拦下的闸门行，也看被配额削峰（分配 < 能力）的已选闸门。
    neighbor_lines = [ln for ln in lines if ln.role == ROLE_NEIGHBOR]
    volume_blocked = any(ln.skip_reason == REASON_NEIGHBOR_QUOTA_INSUFFICIENT for ln in neighbor_lines)
    gate_blocked = any(ln.skip_reason == REASON_GATE_QUOTA_EXHAUSTED for ln in neighbor_lines)
    quota_capped = any(
        ln.selected and ln.allocated_m3h < ln.capacity_m3h - HYD_VOL_EPS for ln in neighbor_lines
    )
    quota_bound = volume_blocked or quota_binding or quota_capped or any(
        q.reserved_volume_m3h >= q.lendable_volume_m3h - q.occupied_volume_before_m3h - HYD_VOL_EPS
        and q.reserved_volume_m3h > HYD_VOL_EPS
        for q in final_snapshots
    )
    gate_bound = gate_blocked or gate_quota_binding

    # ---- 状态机：本渠方案 / 完整签发 / 降级部分 / 无供给 ------------------
    if unmet <= HYD_VOL_EPS:
        if borrow_supply <= HYD_VOL_EPS:
            status, outcome, scope, degraded, reason = (
                BORROW_STATUS_HOME_PLAN,
                OUTCOME_HOME_SELF_SUFFICIENT,
                "HOME",
                False,
                "",
            )
        else:
            scope = "MIXED" if home_supply > HYD_VOL_EPS else "BORROW"
            status, outcome, degraded, reason = (
                BORROW_STATUS_ISSUED,
                OUTCOME_FULLY_FULFILLED,
                False,
                "",
            )
    elif actual_supply > HYD_VOL_EPS:
        status, outcome, degraded = BORROW_STATUS_PARTIAL, OUTCOME_QUOTA_DEGRADED, True
        if gate_bound and not quota_bound:
            reason = REASON_GATE_QUOTA_EXHAUSTED
        elif quota_bound or saw_neighbor_quota or neighbor_candidate_count > 0:
            reason = REASON_NEIGHBOR_QUOTA_INSUFFICIENT
        else:
            reason = REASON_NO_NEIGHBOR_AVAILABLE
        scope = "MIXED" if home_supply > HYD_VOL_EPS else ("BORROW" if borrow_supply > 0 else "HOME")
    else:
        status, outcome, degraded = BORROW_STATUS_NO_SUPPLY, OUTCOME_NO_SUPPLY, True
        reason = REASON_NO_NEIGHBOR_AVAILABLE if not home_gates else "HYD_NO_CAPACITY_AVAILABLE"
        scope = "HOME"

    return BorrowPlan(
        status=status,
        outcome_code=outcome,
        plan_scope=scope,
        degraded=degraded,
        degrade_reason=reason,
        requested_gap_m3h=gap,
        home_capacity_m3h=home_capacity,
        home_supply_m3h=home_supply,
        neighbor_available_m3h=neighbor_available,
        borrow_supply_m3h=borrow_supply,
        actual_supply_m3h=actual_supply,
        unmet_gap_m3h=unmet,
        lines=tuple(lines),
        quota_snapshots=tuple(final_snapshots),
        reservations=tuple(reservations),
        neighbor_candidate_count=neighbor_candidate_count,
    )


def _skipped_neighbor_line(gate: CandidateGate, reason: str) -> BorrowGateLine:
    return BorrowGateLine(
        sluice_id=gate.sluice_id,
        title=gate.title,
        canal_branch=gate.canal_branch,
        role=ROLE_NEIGHBOR,
        rank=gate.rank,
        capacity_m3h=max(0.0, float(gate.capacity_m3h)),
        allocated_m3h=0.0,
        selected=False,
        signal_source=gate.signal_source,
        fallback_reason=gate.fallback_reason,
        score=gate.score,
        decision_reason=gate.decision_reason or "HYD_NEIGHBOR_CANDIDATE",
        quota_canal=gate.canal_branch,
        shift_id=gate.shift_id,
        skip_reason=reason,
    )
