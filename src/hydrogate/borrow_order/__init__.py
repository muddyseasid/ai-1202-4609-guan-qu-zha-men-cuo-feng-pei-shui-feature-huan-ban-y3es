"""``borrow_order`` 兼容别名包：应急借水单实现位于 :mod:`hydrogate.emergency_borrow`。"""

from hydrogate.emergency_borrow.contracts import BorrowOrder, BorrowGateLine
from hydrogate.emergency_borrow.service import BorrowOrderService, EmergencyBorrowService

__all__ = ["BorrowGateLine", "BorrowOrder", "BorrowOrderService", "EmergencyBorrowService"]
