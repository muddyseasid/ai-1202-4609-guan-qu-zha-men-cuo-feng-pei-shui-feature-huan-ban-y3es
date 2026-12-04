"""``water_borrow`` 兼容别名包：实际实现位于 :mod:`hydrogate.emergency_borrow`。"""

from hydrogate.emergency_borrow.contracts import (
    EmergencyBorrowError,
    EmergencyBorrowOrder,
    BorrowGateLine,
    BorrowQuotaSnapshot,
    BorrowReservation,
)
from hydrogate.emergency_borrow.planner import hyd_plan_borrow_order
from hydrogate.emergency_borrow.service import (
    BorrowOrderService,
    EmergencyBorrowService,
    WaterBorrowService,
)

__all__ = [
    "BorrowGateLine",
    "BorrowOrderService",
    "BorrowQuotaSnapshot",
    "BorrowReservation",
    "EmergencyBorrowError",
    "EmergencyBorrowOrder",
    "EmergencyBorrowService",
    "WaterBorrowService",
    "hyd_plan_borrow_order",
]
