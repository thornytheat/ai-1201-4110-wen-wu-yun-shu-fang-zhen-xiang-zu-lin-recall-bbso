from dataclasses import replace
from pathlib import Path

from .contracts import CrateLeaseReader, FragileCargoNeed, decode
from .crate_turnovers.service import CrateLeaseRegister
from .cargo_dimensions.service import parse_crate_query, review_reserve_dictionary
from .lease_channels.service import index_crate_lease, retrieve_crate_leases
from .padding_clearance.service import screen_crate_leases, visible_crate_leases
from .rental_intervals.service import context_for_crate_leases
from .rental_tradeoffs.service import order_crate_matches
from .packing_offer.service import write_packing_offer
from .hold_orders.contracts import resolve_rental_window
from .hold_orders.service import HoldOrderService

TITLE = '文物运输防震箱租赁召回'
PACKAGE = 'crate_hire'
CRATE_LOOKUP = '/api/crates/availability'
HOLD_ORDER_PATH_NAME = 'hold-orders.json'
CRATE_EXPOSURE_ENABLED = False


class CrateLeaseDesk:
    def __init__(self, path):
        self.crate_registry = CrateLeaseRegister(path, index_crate_lease, retire_crate_lease_withdrawals=False, validate=check_crate_publication)
        hold_path = Path(path).parent / HOLD_ORDER_PATH_NAME
        self.hold_orders = HoldOrderService(hold_path)
        self.hold_service = self.hold_orders

    def health(self):
        crate_edition_id = self.crate_registry.current_crate()
        return {'service': PACKAGE, 'status': 'ready' if crate_edition_id else 'waiting-for-catalog', 'release': crate_edition_id}

    def seed(self, path):
        bundle = decode(Path(path).read_text(encoding='utf-8'))
        return self.crate_registry.publish(bundle['initial'])

    def search(self, crate_request_body, actor):
        fragile_cargo_need = FragileCargoNeed.from_body(crate_request_body, actor)

        def evaluate_crate(crate_edition, traffic, prior_crate_receipt):
            crate_query = parse_crate_query(fragile_cargo_need, crate_edition.crate_rules)

            crate_visible, crate_exclusions = visible_crate_leases(crate_edition, crate_query)
            pool = retrieve_crate_leases(crate_query, crate_edition, crate_visible)
            crate_eligible_pool = screen_crate_leases(pool.crate_matches, crate_query, crate_edition.crate_rules)
            if crate_exclusions:
                crate_eligible_pool = replace(crate_eligible_pool, crate_rejections=crate_eligible_pool.crate_rejections | crate_exclusions)
            contextual = context_for_crate_leases(crate_eligible_pool.crate_eligible, crate_query, crate_edition, traffic)
            selected = order_crate_matches(contextual, crate_query, crate_edition.crate_rules)
            return write_packing_offer(crate_edition, crate_query, pool, crate_eligible_pool, contextual, selected)

        return self.crate_registry.decide(fragile_cargo_need, crate_request_body, evaluate_crate)

    # ------------------------------------------------------------ 留箱单（M8）

    def _hold_actor(self, actor):
        return actor or CrateLeaseReader(subject='hold-coordinator', roles=('public',))

    def _resolve_hold_candidates(self, hold_body, actor=None):
        """Run the M1-M7 search pipeline and map ranked offers to hold candidates.

        The search itself never reserves stock (``stock_reserved`` stays false);
        the hold ledger is the only place where a box is actually occupied.
        """
        search_body = {key: hold_body[key] for key in
                       ('query', 'at', 'limit', 'options', 'revision', 'previous') if key in hold_body}
        search_body.setdefault('query', hold_body.get('query', ''))
        if not search_body.get('query'):
            return []
        order_id = (hold_body.get('order_id') or hold_body.get('hold_order_id')
                    or hold_body.get('request_id') or 'hold')
        search_body['request_id'] = hold_body.get('search_request_id') or f'hold-candidates-{order_id}'
        receipt = self.search(search_body, self._hold_actor(actor))
        return [{'crate_id': item['transit_crate'],
                 'crate_designation': item.get('crate_designation'),
                 'score': item.get('order_score'),
                 'row_version': item.get('row_version')}
                for item in receipt.get('items', [])]

    def issue_hold(self, hold_body, actor=None):
        """Search for suitable boxes when needed and issue one exclusive 留箱单."""
        return self.hold_orders.issue(
            hold_body,
            candidate_resolver=lambda body: self._resolve_hold_candidates(body, actor))

    def adjudicate_backup(self, backup_body, actor=None):
        """Adjudicate the backup-box tradeoff and issue a backup ticket only if granted."""
        return self.hold_orders.adjudicate_backup(
            backup_body,
            candidate_resolver=lambda body: self._resolve_hold_candidates(body, actor))

    def release_hold(self, release_body, actor=None):
        return self.hold_orders.release_order(release_body)

    def record_liner_check(self, liner_body, actor=None):
        return self.hold_orders.apply_liner_check(liner_body)

    def hold_candidates(self, hold_body, actor=None):
        """Search candidates annotated with the ledger's actual hold occupancy."""
        search_body = {key: hold_body[key] for key in
                       ('query', 'at', 'request_id', 'limit', 'options', 'revision', 'previous')
                       if key in hold_body}
        receipt = self.search(search_body, self._hold_actor(actor))
        start, end = resolve_rental_window(hold_body, int(hold_body['at']))
        candidates = [{'crate_id': item['transit_crate'],
                       'crate_designation': item.get('crate_designation'),
                       'score': item.get('order_score')}
                      for item in receipt.get('items', [])]
        annotated = self.hold_orders.candidate_states(candidates, start, end, int(hold_body['at']))
        return {**receipt, 'hold_window': [start, end], 'hold_candidates': annotated}

    # 调用习惯别名，均指向同一套留箱单行为。
    create_hold_order = issue_hold
    reserve_hold = issue_hold
    issue_reservation = issue_hold
    create_reservation = issue_hold
    adjudicate_backup_order = adjudicate_backup
    decide_backup = adjudicate_backup
    cancel_hold = release_hold

    def list_hold_orders(self, **query):
        return self.hold_orders.list_orders(**query)


def check_crate_publication(crate_rules):
    review_reserve_dictionary(crate_rules)
