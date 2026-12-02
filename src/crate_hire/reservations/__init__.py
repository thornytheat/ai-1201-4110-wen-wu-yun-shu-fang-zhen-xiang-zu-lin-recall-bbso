"""``reservations`` 兼容别名包。

留箱单的主实现位于 :mod:`crate_hire.hold_orders`；本包仅提供
更贴近 "reservation / 预订" 叫法的导入路径，行为与主模块完全一致。
"""

from ..hold_orders import (  # noqa: F401
    HoldOrderService,
    HoldOrderDesk,
    CrateHoldService,
    ReservationService,
    HoldTicketService,
    HoldLedger,
    HoldOrderLedger,
    HoldConflict,
    HoldRequest,
    AdjudicationRequest,
    BackupDecision,
    evaluate_backup,
    issue_hold_order,
)

ReservationOrderService = HoldOrderService

__all__ = [
    'ReservationService', 'ReservationOrderService', 'HoldOrderService',
    'HoldOrderDesk', 'CrateHoldService', 'HoldTicketService', 'HoldLedger',
    'HoldOrderLedger', 'HoldConflict', 'HoldRequest', 'AdjudicationRequest',
    'BackupDecision', 'evaluate_backup', 'issue_hold_order',
]
