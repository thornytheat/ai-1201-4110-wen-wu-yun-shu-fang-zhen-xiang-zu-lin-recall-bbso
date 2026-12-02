"""Compatibility re-exports for ``crate_hire.reservations.contracts``."""

from ..hold_orders.contracts import (  # noqa: F401
    SCHEMA, LEDGER_SCHEMA, ROLE_MAIN, ROLE_BACKUP,
    STATUS_ISSUED, STATUS_CONFIRMED, STATUS_RELEASED, STATUS_CANCELLED,
    HoldRequest, AdjudicationRequest,
)

__all__ = ['SCHEMA', 'LEDGER_SCHEMA', 'ROLE_MAIN', 'ROLE_BACKUP',
           'STATUS_ISSUED', 'STATUS_CONFIRMED', 'STATUS_RELEASED',
           'STATUS_CANCELLED', 'HoldRequest', 'AdjudicationRequest']
