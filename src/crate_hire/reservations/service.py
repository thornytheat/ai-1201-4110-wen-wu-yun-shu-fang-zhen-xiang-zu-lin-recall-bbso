"""Compatibility re-exports for ``crate_hire.reservations.service``."""

from ..hold_orders.service import HoldOrderService, HoldConflict, issue_hold_order

ReservationService = HoldOrderService
ReservationOrderService = HoldOrderService

__all__ = ['ReservationService', 'ReservationOrderService', 'HoldOrderService',
           'HoldConflict', 'issue_hold_order']
