"""``hydrogate.water_borrow.service`` 兼容入口，转发到 emergency_borrow 实现。"""

from hydrogate.emergency_borrow.service import (  # noqa: F401
    BorrowOrderService,
    EmergencyBorrowService,
    EmergencyLoanService,
    WaterBorrowService,
    WaterLoanService,
)
