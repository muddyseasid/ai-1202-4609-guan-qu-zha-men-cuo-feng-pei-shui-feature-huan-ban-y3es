"""``borrow_voucher`` 兼容别名包：应急借水单实现位于 :mod:`hydrogate.emergency_borrow`。"""

from hydrogate.emergency_borrow.contracts import (
    EmergencyBorrowError,
    EmergencyBorrowOrder,
    BorrowGateLine,
    BorrowReservation,
)
from hydrogate.emergency_borrow.planner import hyd_plan_borrow_order
from hydrogate.emergency_borrow.service import BorrowVoucherService, EmergencyBorrowService

__all__ = [
    "BorrowGateLine",
    "BorrowReservation",
    "BorrowVoucherService",
    "EmergencyBorrowError",
    "EmergencyBorrowOrder",
    "EmergencyBorrowService",
    "hyd_plan_borrow_order",
]
