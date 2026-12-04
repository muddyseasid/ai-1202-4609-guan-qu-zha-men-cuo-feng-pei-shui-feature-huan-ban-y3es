"""M8 应急借水（emergency borrow）子包：从配水推荐接口签发应急借水单。

公开入口：

- :class:`EmergencyBorrowService`：签发 / 回读借水单、维护邻渠配额台账，
  以 ``application_id`` 幂等键保证超时重试不重复占用邻渠配额。
- :func:`hyd_plan_borrow_order`：本渠优先、配额约束、不足降级的纯分配逻辑。
- :class:`EmergencyBorrowOrder` / :class:`BorrowGateLine`：借水单契约。
"""

from hydrogate.emergency_borrow.contracts import (
    BORROW_STATUS_HOME_PLAN,
    BORROW_STATUS_ISSUED,
    BORROW_STATUS_NO_SUPPLY,
    BORROW_STATUS_PARTIAL,
    OUTCOME_FULLY_FULFILLED,
    OUTCOME_HOME_SELF_SUFFICIENT,
    OUTCOME_NO_SUPPLY,
    OUTCOME_QUOTA_DEGRADED,
    EmergencyBorrowError,
    EmergencyBorrowOrder,
    BorrowGateLine,
    BorrowQuotaSnapshot,
    BorrowReservation,
)
from hydrogate.emergency_borrow.planner import (
    CandidateGate,
    QuotaState,
    hyd_build_borrow_order_id,
    hyd_build_reservation_id,
    hyd_plan_borrow_order,
)
from hydrogate.emergency_borrow.service import EmergencyBorrowService, WaterBorrowService

__all__ = [
    "BORROW_STATUS_HOME_PLAN",
    "BORROW_STATUS_ISSUED",
    "BORROW_STATUS_NO_SUPPLY",
    "BORROW_STATUS_PARTIAL",
    "OUTCOME_FULLY_FULFILLED",
    "OUTCOME_HOME_SELF_SUFFICIENT",
    "OUTCOME_NO_SUPPLY",
    "OUTCOME_QUOTA_DEGRADED",
    "CandidateGate",
    "EmergencyBorrowError",
    "EmergencyBorrowOrder",
    "EmergencyBorrowService",
    "WaterBorrowService",
    "BorrowGateLine",
    "BorrowQuotaSnapshot",
    "BorrowReservation",
    "QuotaState",
    "hyd_build_borrow_order_id",
    "hyd_build_reservation_id",
    "hyd_plan_borrow_order",
]
