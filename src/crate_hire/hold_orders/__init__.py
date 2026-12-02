"""M8 留箱单：从租箱候选到实际留位出单的履约占位模块。

公开入口：

- :class:`HoldOrderService` —— 出单、幂等重试、查询、释放与备箱裁定；
- :class:`HoldLedger` —— 加锁原子持久化的留箱台账；
- :func:`evaluate_backup` —— 备箱取舍的纯策略；
- :func:`issue_hold_order` —— 脚本/测试用的一次性便捷入口。
"""

from .contracts import (
    SCHEMA,
    LEDGER_SCHEMA,
    ROLE_MAIN,
    ROLE_BACKUP,
    STATUS_ISSUED,
    STATUS_CONFIRMED,
    STATUS_RELEASED,
    STATUS_CANCELLED,
    HoldRequest,
    AdjudicationRequest,
)
from .ledger import HoldLedger, HoldLedgerFile, blocking_orders, intervals_overlap

HoldOrderLedger = HoldLedger
from .policy import BackupDecision, evaluate_backup
from .service import HoldOrderService, HoldConflict, issue_hold_order, create_hold_order

# 命名别名：同一能力在不同调用习惯下的稳定入口。
HoldOrderDesk = HoldOrderService
CrateHoldService = HoldOrderService
ReservationService = HoldOrderService
HoldTicketService = HoldOrderService

__all__ = [
    'HoldOrderService', 'HoldOrderDesk', 'CrateHoldService', 'ReservationService',
    'HoldTicketService', 'HoldLedger', 'HoldOrderLedger', 'HoldLedgerFile', 'HoldConflict',
    'HoldRequest', 'AdjudicationRequest', 'BackupDecision',
    'evaluate_backup', 'blocking_orders', 'intervals_overlap', 'issue_hold_order',
    'create_hold_order',
    'SCHEMA', 'LEDGER_SCHEMA', 'ROLE_MAIN', 'ROLE_BACKUP',
    'STATUS_ISSUED', 'STATUS_CONFIRMED', 'STATUS_RELEASED', 'STATUS_CANCELLED',
]
