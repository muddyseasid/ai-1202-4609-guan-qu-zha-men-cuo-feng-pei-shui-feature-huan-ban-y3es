"""``hydrogate.water_borrow.contracts`` 兼容入口。"""

from hydrogate.emergency_borrow.contracts import (  # noqa: F401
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
