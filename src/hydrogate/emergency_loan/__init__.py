"""``emergency_loan`` 兼容别名包：应急借水实现位于 :mod:`hydrogate.emergency_borrow`。"""

from hydrogate.emergency_borrow.contracts import EmergencyBorrowOrder, BorrowGateLine
from hydrogate.emergency_borrow.planner import hyd_plan_borrow_order
from hydrogate.emergency_borrow.service import (
    EmergencyBorrowService,
    EmergencyLoanService,
    SluiceGateEmergencyBorrowService,
)

__all__ = [
    "BorrowGateLine",
    "EmergencyBorrowOrder",
    "EmergencyBorrowService",
    "EmergencyLoanService",
    "SluiceGateEmergencyBorrowService",
    "hyd_plan_borrow_order",
]
