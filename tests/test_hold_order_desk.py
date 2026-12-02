"""M8 留箱单回归：独占占位、幂等重试、回滚独立、备箱裁定与实际留位出单。

对应任务叙述中的四条不变量：

1. 两张租期重叠的单即使同时提交，一只箱也不会留给两单；
2. 超时重试同一单，留箱期限与首次出单一致；
3. 目录回滚后，有效留箱单仍占着原箱；
4. 换衬不确定性下由系统裁定备箱，裁定结果只按实际写入的留位出单。
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.fixtures_local import CatalogCase
from crate_hire.contracts import CrateLeaseReader, Rejected
from crate_hire.portal import CrateLeaseDesk
from crate_hire.hold_orders import (
    HoldOrderService, HoldConflict, ReservationService, HoldOrderDesk,
    evaluate_backup,
)
from crate_hire.server import Credentials, make_server

T = 1796100000
DAY = 86400
TTL = 1800


def hold_body(order_id, *, at=T, crate_id=None, item_id='tour-exhibit',
              start=T, end=T + 3 * DAY, ttl=TTL, candidates=None, **extra):
    body = {
        'order_id': order_id, 'at': at, 'item_id': item_id,
        'rental_start': start, 'rental_end': end, 'hold_ttl_seconds': ttl,
    }
    if crate_id is not None:
        body['crate_id'] = crate_id
    if candidates is not None:
        body['candidate_crates'] = candidates
    body.update(extra)
    return body


class TestHoldOrderService(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'hold-orders.json'
        self.svc = HoldOrderService(self.path)

    def test_issue_ticket_writes_which_box_and_until_when(self):
        order = self.svc.issue(hold_body('H1', crate_id='felt-crate'))
        self.assertEqual(order['order_id'], 'H1')
        self.assertEqual(order['crate_id'], 'felt-crate')
        self.assertEqual(order['status'], 'issued')
        self.assertEqual(order['issued_at'], T)
        self.assertEqual(order['hold_until'], T + TTL)
        self.assertEqual(order['deadline_source'], 'ttl')
        self.assertEqual((order['rental_start'], order['rental_end']), (T, T + 3 * DAY))
        self.assertTrue(order['receipt'])
        self.assertFalse(order['replayed'])
        # The ticket is durable: a new service handle reads the same record.
        reloaded = HoldOrderService(self.path).get('H1')
        self.assertEqual(reloaded['crate_id'], 'felt-crate')
        self.assertEqual(reloaded['hold_until'], T + TTL)

    def test_explicit_deadline_is_honoured(self):
        order = self.svc.issue(hold_body('H1', crate_id='box-a', hold_until=T + 5000))
        self.assertEqual(order['hold_until'], T + 5000)
        self.assertEqual(order['deadline_source'], 'explicit')

    def test_timeout_retry_keeps_first_deadline(self):
        first = self.svc.issue(hold_body('H1', crate_id='box-a', ttl=TTL))
        # The client timed out and retries with a later clock and a different ttl.
        retry = self.svc.issue(hold_body('H1', at=T + 9999, crate_id='box-a', ttl=99999))
        self.assertTrue(retry['replayed'])
        self.assertEqual(retry['hold_until'], first['hold_until'])
        self.assertEqual(retry['crate_id'], first['crate_id'])
        self.assertEqual(retry['replays'], 1)
        # Retry from a fresh process handle (ledger reloaded from disk).
        fresh = HoldOrderService(self.path).issue(
            hold_body('H1', at=T + 12000, crate_id='box-a', ttl=1))
        self.assertTrue(fresh['replayed'])
        self.assertEqual(fresh['hold_until'], first['hold_until'])
        self.assertEqual(len(self.svc.list_orders()), 1)

    def test_retry_with_different_box_is_a_conflict(self):
        self.svc.issue(hold_body('H1', crate_id='box-a'))
        with self.assertRaises(HoldConflict) as caught:
            self.svc.issue(hold_body('H1', crate_id='box-b'))
        self.assertEqual(caught.exception.code, 'order-id-in-use')

    def test_overlapping_orders_cannot_share_one_box(self):
        first = self.svc.issue(hold_body('H1', crate_id='box-a'))
        self.assertEqual(first['crate_id'], 'box-a')
        with self.assertRaises(HoldConflict) as caught:
            self.svc.issue(hold_body('H2', crate_id='box-a', at=T + 100))
        self.assertEqual(caught.exception.code, 'crate-already-held')
        self.assertEqual(caught.exception.details['conflicting_orders'], ['H1'])

    def test_non_overlapping_and_touching_intervals_reuse_box(self):
        self.svc.issue(hold_body('H1', crate_id='box-a', start=T, end=T + 100))
        # Half-open intervals touching at an endpoint do not overlap.
        second = self.svc.issue(hold_body('H2', crate_id='box-a', start=T + 100, end=T + 200))
        self.assertEqual(second['crate_id'], 'box-a')
        # Disjoint later window also fine.
        third = self.svc.issue(hold_body('H3', crate_id='box-a', start=T + 10 * DAY, end=T + 11 * DAY))
        self.assertEqual(third['crate_id'], 'box-a')

    def test_auto_allocation_skips_held_ranked_candidates(self):
        first = self.svc.issue(hold_body('H1', candidates=['box-a', 'box-b']))
        second = self.svc.issue(hold_body('H2', candidates=['box-a', 'box-b'], at=T + 10))
        self.assertEqual((first['crate_id'], second['crate_id']), ('box-a', 'box-b'))
        with self.assertRaises(HoldConflict) as caught:
            self.svc.issue(hold_body('H3', candidates=['box-a', 'box-b'], at=T + 20))
        self.assertEqual(caught.exception.code, 'no-crate-available')
        self.assertEqual({item['crate_id'] for item in caught.exception.details['evaluated']},
                         {'box-a', 'box-b'})

    def test_concurrent_submissions_never_double_allocate(self):
        barrier = threading.Barrier(2)

        def submit(index):
            barrier.wait()
            try:
                order = self.svc.issue(hold_body(f'C{index}', candidates=['box-a', 'box-b']))
                return 'ok', order['crate_id']
            except HoldConflict as error:
                return 'conflict', error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        successes = [crate for status, crate in results if status == 'ok']
        self.assertEqual(sorted(successes), ['box-a', 'box-b'])

        # Many simultaneous orders against three boxes: exactly three distinct slots.
        path2 = Path(self.path.parent) / 'holds-many.json'
        svc = HoldOrderService(path2)
        barrier8 = threading.Barrier(8)

        def submit_many(index):
            barrier8.wait()
            try:
                order = svc.issue(hold_body(f'M{index}', candidates=['box-a', 'box-b', 'box-c']))
                return 'ok', order['crate_id']
            except HoldConflict as error:
                return 'conflict', error.code

        with ThreadPoolExecutor(max_workers=8) as pool:
            many = list(pool.map(submit_many, range(8)))
        allocated = [crate for status, crate in many if status == 'ok']
        self.assertEqual(sorted(allocated), ['box-a', 'box-b', 'box-c'])
        self.assertEqual(len(allocated), len(set(allocated)))

    def test_concurrent_writers_across_service_instances_serialize(self):
        path = Path(self.path.parent) / 'holds-cross.json'
        first_handle = HoldOrderService(path)
        second_handle = HoldOrderService(path)
        barrier = threading.Barrier(4)

        def submit(index):
            barrier.wait()
            svc = first_handle if index % 2 == 0 else second_handle
            try:
                order = svc.issue(hold_body(f'X{index}', candidates=['shared-a', 'shared-b']))
                return 'ok', order['crate_id']
            except HoldConflict:
                return 'conflict', None

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, range(4)))
        allocated = sorted(crate for status, crate in results if status == 'ok')
        self.assertEqual(allocated, ['shared-a', 'shared-b'])

    def test_lapsed_hold_after_deadline_no_longer_occupies(self):
        self.svc.issue(hold_body('H1', crate_id='box-a', at=T, ttl=100))
        view = self.svc.get('H1', at=T + 200)
        self.assertEqual(view['effective_status'], 'expired')
        # A later request clock sees the pickup deadline missed and may reuse the box.
        reused = self.svc.issue(hold_body('H2', crate_id='box-a', at=T + 200,
                                         start=T + 200, end=T + 500))
        self.assertEqual(reused['crate_id'], 'box-a')

    def test_release_frees_the_box(self):
        self.svc.issue(hold_body('H1', crate_id='box-a'))
        released = self.svc.release_order({'order_id': 'H1', 'at': T + 100, 'reason': 'trip cancelled'})
        self.assertEqual(released['status'], 'released')
        again = self.svc.release_order({'order_id': 'H1', 'at': T + 101})
        self.assertTrue(again['replayed'])
        new_order = self.svc.issue(hold_body('H2', crate_id='box-a', at=T + 200))
        self.assertEqual(new_order['crate_id'], 'box-a')

    def test_missing_order_returns_404(self):
        with self.assertRaises(Rejected) as caught:
            self.svc.get('ghost')
        self.assertEqual(caught.exception.code, 'hold-order-not-found')
        self.assertEqual(caught.exception.status, 404)

    def test_input_validation_is_structured(self):
        with self.assertRaises(Rejected) as caught:
            self.svc.issue(hold_body('H1', crate_id='box-a', start=T + 10, end=T))
        self.assertEqual(caught.exception.code, 'invalid-window')
        with self.assertRaises(Rejected):
            self.svc.issue(hold_body('H1', role='charter'))
        with self.assertRaises(Rejected) as caught:
            self.svc.issue(hold_body('H1', crate_id='bad id!'))
        self.assertEqual(caught.exception.code, 'invalid-identifier')
        with self.assertRaises(Rejected) as caught:
            self.svc.issue(hold_body('H1', hold_until=T))
        self.assertEqual(caught.exception.code, 'invalid-deadline')
        with self.assertRaises(Rejected) as caught:
            self.svc.issue(hold_body('H1', unexpected_field=1))
        self.assertEqual(caught.exception.code, 'unknown-fields')

    def test_service_aliases_share_implementation(self):
        self.assertIs(ReservationService, HoldOrderService)
        self.assertIs(HoldOrderDesk, HoldOrderService)

    def test_reservations_alias_package_exposes_same_service(self):
        from crate_hire.reservations import ReservationService as AliasService
        from crate_hire.reservations.service import ReservationOrderService
        self.assertIs(AliasService, HoldOrderService)
        self.assertIs(ReservationOrderService, HoldOrderService)
        created = AliasService(self.path).create_order(hold_body('ALIAS-1', crate_id='box-a'))
        self.assertEqual(created['order_id'], 'ALIAS-1')


class TestBackupAdjudication(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.svc = HoldOrderService(Path(directory.name) / 'holds.json')
        self.main = self.svc.issue(hold_body('M1', crate_id='main-box',
                                             start=T, end=T + 3 * DAY))

    def adjudication_body(self, **over):
        body = {
            'order_id': 'M1', 'at': T + 200, 'backup_crate_id': 'backup-box',
            'liner': {'status': 'pending', 'fit': 'unknown'},
        }
        body.update(over)
        return body

    def test_grant_when_relining_uncertain_and_no_unique_next_demand(self):
        report = self.svc.adjudicate_backup(self.adjudication_body())
        self.assertTrue(report['granted'])
        self.assertEqual(report['decision'], 'granted')
        self.assertEqual(report['code'], 'backup-reserved')
        self.assertEqual(report['purpose'], 'insurance')
        backup = report['backup_order']
        self.assertIsNotNone(backup)
        self.assertEqual(backup['role'], 'backup')
        self.assertEqual(backup['parent_order_id'], 'M1')
        self.assertEqual(backup['crate_id'], 'backup-box')
        # The granted backup is a real slot: an overlapping order on it is rejected.
        with self.assertRaises(HoldConflict) as caught:
            self.svc.issue(hold_body('OTHER', crate_id='backup-box', at=T + 300))
        self.assertEqual(caught.exception.code, 'crate-already-held')
        roles = sorted(o['role'] for o in self.svc.list_orders())
        self.assertEqual(roles, ['backup', 'main'])

    def test_adjudication_retry_returns_issued_backup_without_duplicate(self):
        body = self.adjudication_body()
        first = self.svc.adjudicate_backup(body)
        self.assertTrue(first['granted'])
        backup_id = first['backup_order']['order_id']
        second = self.svc.adjudicate_backup(body)
        self.assertTrue(second['granted'])
        self.assertTrue(second.get('replayed'))
        self.assertEqual(second['backup_order']['order_id'], backup_id)
        backup_orders = [o for o in self.svc.list_orders() if o['role'] == 'backup']
        self.assertEqual(len(backup_orders), 1)
        self.assertEqual(backup_orders[0]['order_id'], backup_id)

    def test_deny_when_next_order_only_fits_the_backup(self):
        body = self.adjudication_body(upcoming_orders=[{
            'order_id': 'NEXT-1', 'rental_start': T, 'rental_end': T + 3 * DAY,
            'eligible_crate_ids': ['backup-box'],
        }])
        report = self.svc.adjudicate_backup(body)
        self.assertFalse(report['granted'])
        self.assertEqual(report['code'], 'backup-unique-for-upcoming-order')
        self.assertIsNone(report['backup_order'])
        self.assertEqual(report['threat']['order_id'], 'NEXT-1')
        # No backup ticket was written: only the original main order occupies the ledger.
        self.assertEqual([o['order_id'] for o in self.svc.list_orders()], ['M1'])
        # The next order can now actually take the only suitable box and be issued.
        next_order = self.svc.issue(hold_body('NEXT-1', crate_id='backup-box', at=T + 200))
        self.assertEqual(next_order['crate_id'], 'backup-box')

    def test_deny_when_main_fit_already_verified(self):
        report = self.svc.adjudicate_backup(self.adjudication_body(
            liner={'status': 'verified', 'fit': 'fits', 'padding_cm': 1.2}))
        self.assertFalse(report['granted'])
        self.assertEqual(report['code'], 'main-liner-fit-verified')
        self.assertIsNone(report['backup_order'])

    def test_grant_replacement_when_relining_confirms_failure(self):
        body = self.adjudication_body(
            liner={'status': 'verified', 'fit': 'does-not-fit'},
            upcoming_orders=[{
                'order_id': 'NEXT-1', 'rental_start': T, 'rental_end': T + 3 * DAY,
                'eligible_crate_ids': ['backup-box'],
            }])
        report = self.svc.adjudicate_backup(body)
        self.assertTrue(report['granted'])
        self.assertEqual(report['purpose'], 'replacement')
        self.assertEqual(report['backup_order']['crate_id'], 'backup-box')

    def test_deny_when_backup_box_already_occupied(self):
        self.svc.issue(hold_body('RIVAL', crate_id='backup-box', at=T + 50))
        report = self.svc.adjudicate_backup(self.adjudication_body())
        self.assertEqual(report['code'], 'backup-crate-already-held')
        self.assertFalse(report['granted'])

    def test_non_overlapping_next_demand_is_not_a_threat(self):
        with self.svc.ledger.transaction(write=False) as book:
            book_copy = dict(book)
        decision = evaluate_backup(
            main_order=self.main, backup_crate_id='backup-box',
            backup_interval=(T, T + DAY), now=T + 200, book=book_copy,
            upcoming_orders=[{'order_id': 'NEXT-LATER', 'rental_start': T + 10 * DAY,
                              'rental_end': T + 11 * DAY, 'eligible_crate_ids': ['backup-box']}],
            liner={'status': 'pending', 'fit': 'unknown'})
        self.assertTrue(decision.granted)
        self.assertEqual(decision.code, 'backup-reserved')

    def test_liner_fit_verification_releases_insurance_backup(self):
        report = self.svc.adjudicate_backup(self.adjudication_body())
        backup_id = report['backup_order']['order_id']
        check = self.svc.apply_liner_check(
            {'order_id': 'M1', 'at': T + 7000, 'fit': 'fits', 'padding_cm': 1.5})
        self.assertEqual(check['released_backup_orders'], [backup_id])
        backup = self.svc.get(backup_id)
        self.assertEqual(backup['status'], 'released')
        # The backup slot is now genuinely free for the next order.
        reused = self.svc.issue(hold_body('NEXT-1', crate_id='backup-box', at=T + 7100,
                                         start=T + 7000, end=T + 9000))
        self.assertEqual(reused['crate_id'], 'backup-box')

    def test_liner_failure_keeps_backup(self):
        report = self.svc.adjudicate_backup(self.adjudication_body())
        backup_id = report['backup_order']['order_id']
        check = self.svc.apply_liner_check({'order_id': 'M1', 'at': T + 7000, 'fit': 'does-not-fit'})
        self.assertEqual(check['released_backup_orders'], [])
        self.assertEqual(self.svc.get(backup_id)['status'], 'issued')


class TestHoldDeskWithCatalog(CatalogCase):
    def hold_request(self, order_id='hold-m8-1', **changes):
        body = self.sample['request'] | {
            'order_id': order_id,
            'item_id': 'tour-exhibit-jade-panel',
            'rental_start': self.crate_as_of,
            'rental_end': self.crate_as_of + 3 * DAY,
            'hold_ttl_seconds': TTL,
        }
        body.update(changes)
        return body

    def test_search_backed_issue_uses_actual_ranked_winner(self):
        order = self.portal.issue_hold(self.hold_request(), self.reader)
        self.assertEqual(order['crate_id'], 'felt-crate')
        self.assertEqual(order['hold_until'], self.crate_as_of + TTL)
        self.assertEqual(order['allocation']['blocked_candidates'][0]['crate_id'], 'felt-crate')

    def test_catalog_rollback_does_not_release_valid_holds(self):
        first = self.portal.issue_hold(self.hold_request(), self.reader)
        # Timeout retry against the same order, later clock: deadline frozen.
        retry = self.portal.issue_hold(self.hold_request(at=self.crate_as_of + 7777), self.reader)
        self.assertTrue(retry['replayed'])
        self.assertEqual(retry['hold_until'], first['hold_until'])

        # A catalog incident degrades search; rolling back publishes revision 3.
        self.portal.crate_registry.publish(self.sample['incident'])
        rollback = self.portal.crate_registry.rollback(
            {'base': 2, 'to': 1, 'operation_id': 'm8-rollback-keeps-holds'})
        self.assertEqual(rollback['revision'], 3)

        # The original ticket still occupies felt-crate for the overlapping window.
        with self.assertRaises(Rejected) as caught:
            self.portal.issue_hold(self.hold_request(
                order_id='hold-m8-2', at=self.crate_as_of + 100, crate_id='felt-crate'), self.reader)
        self.assertEqual(caught.exception.code, 'crate-already-held')
        self.assertEqual(caught.exception.details['conflicting_orders'], ['hold-m8-1'])

        # A brand-new desk over the same data directory recovers the unchanged ticket.
        reloaded = CrateLeaseDesk(self.path)
        ticket = reloaded.hold_orders.get('hold-m8-1')
        self.assertEqual(ticket['crate_id'], 'felt-crate')
        self.assertEqual(ticket['hold_until'], first['hold_until'])
        self.assertTrue((Path(self.path).parent / 'hold-orders.json').exists())
        # The hold ledger file is separate from the catalog state file.
        self.assertNotEqual(Path(self.path).name, 'hold-orders.json')

    def test_backup_adjudication_deny_then_next_order_uses_only_box(self):
        self.portal.issue_hold(self.hold_request(), self.reader)
        decision = {
            'order_id': 'hold-m8-1', 'at': self.crate_as_of + 200,
            'backup_crate_id': 'spring-crate',
            'liner': {'status': 'pending', 'fit': 'unknown'},
            'upcoming_orders': [{
                'order_id': 'hold-m8-2',
                'rental_start': self.crate_as_of,
                'rental_end': self.crate_as_of + 3 * DAY,
                'eligible_crate_ids': ['spring-crate'],
            }],
        }
        report = self.portal.adjudicate_backup(decision, self.reader)
        self.assertEqual((report['decision'], report['code']),
                         ('denied', 'backup-unique-for-upcoming-order'))
        self.assertIsNone(report['backup_order'])

        next_body = self.crate_request_body(request_id='m8-next-search') | {
            'order_id': 'hold-m8-2', 'item_id': 'bronze-vessel',
            'crate_id': 'spring-crate',
            'rental_start': self.crate_as_of, 'rental_end': self.crate_as_of + 3 * DAY,
            'hold_ttl_seconds': 600,
        }
        issued = self.portal.issue_hold(next_body, self.reader)
        self.assertEqual(issued['crate_id'], 'spring-crate')

    def test_hold_candidates_annotate_real_occupancy(self):
        self.portal.issue_hold(self.hold_request(), self.reader)
        view = self.portal.hold_candidates(
            self.sample['request'] | {
                'rental_start': self.crate_as_of,
                'rental_end': self.crate_as_of + 3 * DAY,
            }, self.reader)
        states = {item['crate_id']: item for item in view['hold_candidates']}
        self.assertFalse(states['felt-crate']['hold_available'])
        self.assertEqual(states['felt-crate']['active_hold_orders'], ['hold-m8-1'])
        self.assertTrue(states['spring-crate']['hold_available'])
        self.assertTrue(states['foam-crate']['hold_available'])


class TestHoldHttpWorkflow(CatalogCase):
    def setUp(self):
        super().setUp()
        authority = Credentials('m8-operator-key', ())
        self.http = make_server(self.portal, credentials=authority)
        thread = threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.origin = f'http://127.0.0.1:{self.http.server_port}'

    def call(self, path, data=None, credential=None, method=None):
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        if credential:
            headers['Authorization'] = 'Bearer ' + credential
        payload = None if data is None else json.dumps(data).encode()
        request = Request(self.origin + path, data=payload, headers=headers,
                           method=method or ('POST' if data is not None else 'GET'))
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_hold_routes_are_listed_and_gated(self):
        status, routes = self.call('/routes')
        self.assertEqual(status, 200)
        self.assertIn('/api/hold-orders', routes['routes']['POST'])
        self.assertIn('/api/hold-backups', routes['routes']['POST'])
        self.assertIn('/api/hold-orders', routes['routes']['GET'])
        status, denied = self.call('/api/hold-orders', hold_body('http-1', crate_id='felt-crate'))
        self.assertEqual((status, denied['error']), (403, 'operator-required'))

    def test_http_issue_retry_list_and_backup(self):
        body = hold_body('http-hold-1', crate_id='felt-crate', at=self.crate_as_of)
        status, issued = self.call('/api/hold-orders', body, 'm8-operator-key')
        self.assertEqual(status, 200, issued)
        self.assertEqual(issued['crate_id'], 'felt-crate')
        deadline = issued['hold_until']

        retry = dict(body, at=self.crate_as_of + 5000)
        status, repeated = self.call('/api/hold-orders', retry, 'm8-operator-key')
        self.assertEqual(status, 200, repeated)
        self.assertEqual(repeated['hold_until'], deadline)
        self.assertTrue(repeated['replayed'])

        status, listing = self.call('/api/hold-orders')
        self.assertEqual(status, 200)
        self.assertEqual([o['order_id'] for o in listing['orders']], ['http-hold-1'])

        backup = {
            'order_id': 'http-hold-1', 'at': self.crate_as_of + 100,
            'backup_crate_id': 'spring-crate',
            'liner': {'status': 'pending'},
            'upcoming_orders': [{
                'order_id': 'http-next', 'rental_start': self.crate_as_of,
                'rental_end': self.crate_as_of + 3 * DAY,
                'eligible_crate_ids': ['spring-crate'],
            }],
        }
        status, decision = self.call('/api/hold-backups', backup, 'm8-operator-key')
        self.assertEqual(status, 200, decision)
        self.assertEqual(decision['code'], 'backup-unique-for-upcoming-order')

        status, released = self.call('/api/hold-orders/release',
                                     {'order_id': 'http-hold-1', 'at': self.crate_as_of + 200},
                                     'm8-operator-key')
        self.assertEqual(status, 200, released)
        self.assertEqual(released['status'], 'released')

    def test_http_conflict_returns_409(self):
        body = hold_body('http-dup-1', crate_id='felt-crate', at=self.crate_as_of)
        self.call('/api/hold-orders', body, 'm8-operator-key')
        status, conflict = self.call(
            '/api/hold-orders',
            hold_body('http-dup-2', crate_id='felt-crate', at=self.crate_as_of + 10),
            'm8-operator-key')
        self.assertEqual(status, 409)
        self.assertEqual(conflict['error'], 'crate-already-held')

    def test_http_backup_grant_and_liner_check_releases_backup(self):
        body = hold_body('http-liner-1', crate_id='felt-crate', at=self.crate_as_of)
        status, issued = self.call('/api/hold-orders', body, 'm8-operator-key')
        self.assertEqual(status, 200, issued)
        backup = {
            'order_id': 'http-liner-1', 'at': self.crate_as_of + 100,
            'backup_crate_id': 'spring-crate', 'liner': {'status': 'pending'},
        }
        status, decision = self.call('/api/hold-backups', backup, 'm8-operator-key')
        self.assertEqual(status, 200, decision)
        self.assertTrue(decision['granted'])
        backup_id = decision['backup_order']['order_id']

        status, check = self.call(
            '/api/hold-orders/liner-check',
            {'order_id': 'http-liner-1', 'at': self.crate_as_of + 7000, 'fit': 'fits'},
            'm8-operator-key')
        self.assertEqual(status, 200, check)
        self.assertEqual(check['released_backup_orders'], [backup_id])

    def test_raw_http_holds_endpoint_survives_keepalive_style_connection(self):
        connection = HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
        self.addCleanup(connection.close)
        connection.request('GET', '/api/hold-orders')
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        json.loads(response.read())