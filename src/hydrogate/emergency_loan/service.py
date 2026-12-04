"""``hydrogate.emergency_loan.service`` 兼容入口。"""

from hydrogate.emergency_borrow.service import (  # noqa: F401
    EmergencyBorrowService,
    EmergencyLoanService,
    SluiceGateEmergencyBorrowService,
)
