"""留箱单服务：出单、幂等重试、占用查询、释放与备箱裁定。

所有写操作都在 ``HoldLedger.transaction`` 的同一临界区内完成
"读台账 → 重叠校验 → 写入新单 → 原子落盘"，因此：

- 两张租期重叠的单即使同时提交，也不可能把同一只箱留给两单；
- 同一 ``order_id`` 的超时重试原样返回首次出单，``hold_until`` 不变；
- 台账文件独立于目录文件，目录回滚不影响有效留箱单对原箱的占用。
"""

from hashlib import sha256
import time

from ..contracts import Rejected, encode, identifier
from .contracts import (
    SCHEMA,
    STATUS_ISSUED, STATUS_RELEASED, STATUS_CANCELLED, TERMINAL_STATUSES,
    HoldRequest, AdjudicationRequest, normalize_liner_state,
)
from .ledger import HoldLedger, append_event, blocking_orders, order_is_effective
from .policy import evaluate_backup, GRANTED


class HoldConflict(Rejected):
    """A hold cannot be placed because of a concrete occupancy conflict."""

    def __init__(self, code, message, details=None, status=409):
        super().__init__(code, message, status)
        self.details = details or {}


def ticket_receipt(record):
    body = {key: record[key] for key in (
        'schema', 'order_id', 'item_id', 'role', 'crate_id', 'status', 'issued_at',
        'hold_until', 'rental_start', 'rental_end', 'parent_order_id')}
    return sha256(encode(body).encode('utf-8')).hexdigest()[:24]


class HoldOrderService:
    def __init__(self, path, *, candidate_resolver=None):
        self.ledger = HoldLedger(path)
        self.default_resolver = candidate_resolver

    # ------------------------------------------------------------------ issuance

    def issue(self, body, *, candidate_crates=None, candidate_resolver=None):
        request = HoldRequest.from_body(body)
        resolver = candidate_resolver if candidate_resolver is not None else self.default_resolver
        with self.ledger.transaction(write=True) as book:
            existing = book['orders'].get(request.order_id)
            if existing is not None:
                self._assert_retry_compatible(existing, request)
                existing['replays'] = int(existing.get('replays', 0)) + 1
                append_event(book, 'hold-replayed', request.order_id, request.at,
                             hold_until=existing['hold_until'])
                return {**existing, 'replayed': True}

            candidates = self._resolve_candidates(request, candidate_crates, resolver, body)
            crate_id, designation, blockers = self._choose_crate(book, request, candidates)
            record = self._insert_order(book, request, crate_id, designation)
            append_event(book, 'hold-issued', request.order_id, request.at,
                         crate_id=crate_id, role=request.role,
                         rental_interval=[request.rental_start, request.rental_end],
                         hold_until=request.hold_until)
            return {**record, 'replayed': False,
                    'allocation': {'crate_id': crate_id, 'blocked_candidates': blockers}}

    def _assert_retry_compatible(self, existing, request):
        """A retry is the same ticket; only explicitly changed business terms conflict."""
        if 'crate_id' in request.provided and request.crate_id is not None and \
                request.crate_id != existing.get('crate_id'):
            raise HoldConflict('order-id-in-use',
                               f"order {request.order_id} was already issued for crate "
                               f"{existing.get('crate_id')}; retry must keep the original ticket")
        item_keys = ('item_id', 'exhibit_id', 'tour_item_id', 'cargo_id')
        if any(key in request.provided for key in item_keys) and request.item_id != existing.get('item_id'):
            raise Rejected('order-id-in-use',
                           f'order {request.order_id} already belongs to another exhibit', 409)
        if 'role' in request.provided and request.role != existing.get('role'):
            raise Rejected('order-id-in-use',
                           f'order {request.order_id} already has role {existing.get("role")}', 409)
        window_keys = ('rental_start', 'rental_end', 'rental_interval', 'rental_window', 'window')
        if any(key in request.provided for key in window_keys):
            if (request.rental_start, request.rental_end) != (
                    int(existing['rental_start']), int(existing['rental_end'])):
                raise Rejected('order-id-in-use',
                               f'order {request.order_id} already carries a different rental interval', 409)

    def _resolve_candidates(self, request, supplied, resolver, raw_body):
        if request.crate_id is not None:
            return request.candidate_crates or ({'crate_id': request.crate_id,
                                                 'crate_designation': raw_body.get('crate_designation')},)
        if supplied is not None:
            from .contracts import normalize_candidates
            return normalize_candidates(supplied)
        if request.candidate_crates:
            return request.candidate_crates
        if resolver is not None:
            resolved = resolver(raw_body)
            from .contracts import normalize_candidates
            return normalize_candidates(resolved)
        raise Rejected('candidate-required',
                       'issue a hold with crate_id or a ranked candidate list', 422)

    def _choose_crate(self, book, request, candidates):
        interval = request.interval
        evaluated = []
        for candidate in candidates:
            crate_id = candidate['crate_id']
            blockers = blocking_orders(book, crate_id, interval, request.at)
            evaluated.append({'crate_id': crate_id,
                              'blocking_orders': [o['order_id'] for o in blockers]})
            if blockers:
                continue
            return crate_id, candidate.get('crate_designation'), evaluated
        if request.crate_id is not None or len(candidates) == 1:
            blocker_orders = blocking_orders(book, candidates[0]['crate_id'], interval, request.at)
            if blocker_orders:
                raise HoldConflict(
                    'crate-already-held',
                    f"crate {candidates[0]['crate_id']} is already held by an overlapping order",
                    details={'crate_id': candidates[0]['crate_id'],
                             'conflicting_orders': [o['order_id'] for o in blocker_orders]})
        raise HoldConflict(
            'no-crate-available',
            'none of the ranked candidates is free for the requested rental interval',
            details={'evaluated': evaluated})

    def _insert_order(self, book, request, crate_id, designation):
        book['seq'] = int(book.get('seq', 0)) + 1
        record = {
            'schema': SCHEMA,
            'order_id': request.order_id,
            'seq': book['seq'],
            'item_id': request.item_id,
            'role': request.role,
            'crate_id': crate_id,
            'crate_designation': designation,
            'status': STATUS_ISSUED,
            'issued_at': request.at,
            'hold_until': request.hold_until,
            'hold_ttl_seconds': request.hold_ttl_seconds,
            'deadline_source': request.deadline_source,
            'rental_start': request.rental_start,
            'rental_end': request.rental_end,
            'parent_order_id': request.parent_order_id,
            'liner': None,
            'replays': 0,
            'release_reason': None,
            'receipt': None,
        }
        record['receipt'] = ticket_receipt(record)
        book['orders'][request.order_id] = record
        return record

    # ------------------------------------------------------------------ queries

    def get(self, order_id, *, at=None):
        key = identifier(order_id, 'order_id')
        with self.ledger.transaction(write=False) as book:
            order = book['orders'].get(key)
            if order is None:
                raise Rejected('hold-order-not-found', f'no hold order {key}', 404)
            return {**order, 'effective_status': self._effective(order, at)}

    def list_orders(self, *, status=None, at=None):
        with self.ledger.transaction(write=False) as book:
            orders = [dict(order) for order in book['orders'].values()]
        orders.sort(key=lambda o: (int(o['seq']), o['order_id']))
        for order in orders:
            order['effective_status'] = self._effective(order, at)
        if status:
            orders = [o for o in orders if o['effective_status'] == status or o['status'] == status]
        return orders

    def occupancy_map(self, crate_ids, start, end, at):
        ids = tuple(dict.fromkeys(crate_ids))
        with self.ledger.transaction(write=False) as book:
            result = {}
            for crate_id in ids:
                blockers = blocking_orders(book, crate_id, (int(start), int(end)), at)
                result[crate_id] = [{'order_id': o['order_id'], 'role': o['role'],
                                     'item_id': o['item_id'], 'issued_at': o['issued_at'],
                                     'hold_until': o['hold_until'],
                                     'rental_interval': [o['rental_start'], o['rental_end']]}
                                    for o in blockers]
        return result

    def candidate_states(self, candidates, start, end, at):
        """Annotate ranked search candidates with the ledger's actual occupancy."""
        ids = [c['crate_id'] if isinstance(c, dict) else c for c in candidates]
        occupancy = self.occupancy_map(ids, start, end, at)
        annotated = []
        for candidate in candidates:
            crate_id = candidate['crate_id'] if isinstance(candidate, dict) else candidate
            blockers = occupancy.get(crate_id, [])
            item = dict(candidate) if isinstance(candidate, dict) else {'crate_id': crate_id}
            item['hold_available'] = not blockers
            item['active_hold_orders'] = [blocker['order_id'] for blocker in blockers]
            annotated.append(item)
        return annotated

    @staticmethod
    def _effective(order, at):
        if at is None:
            return order.get('status')
        return 'expired' if order['status'] == STATUS_ISSUED and not order_is_effective(order, at) \
            else order.get('status')

    # ------------------------------------------------------------------ lifecycle

    def release_order(self, body):
        data = body if isinstance(body, dict) else {}
        order_id = identifier(data.get('order_id', data.get('hold_order_id')), 'order_id')
        at = data.get('at')
        at = int(at) if isinstance(at, int) and not isinstance(at, bool) else int(time.time())
        reason = data.get('reason') or 'coordinator-release'
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 120:
            raise Rejected('invalid-reason', 'release reason must be a nonblank string')
        with self.ledger.transaction(write=True) as book:
            order = book['orders'].get(order_id)
            if order is None:
                raise Rejected('hold-order-not-found', f'no hold order {order_id}', 404)
            if order['status'] in TERMINAL_STATUSES:
                return {**order, 'replayed': True}
            order['status'] = STATUS_RELEASED
            order['released_at'] = at
            order['release_reason'] = reason
            append_event(book, 'hold-released', order_id, at, reason=reason)
            return {**order, 'replayed': False}

    def apply_liner_check(self, body):
        """Record the post-relining fit result and release verified-unneeded backups."""
        data = body if isinstance(body, dict) else {}
        order_id = identifier(data.get('order_id'), 'order_id')
        at = int(data.get('at', time.time()))
        fit = data.get('fit')
        if fit not in ('fits', 'does-not-fit'):
            raise Rejected('invalid-liner-result', "fit must be 'fits' or 'does-not-fit'")
        liner = normalize_liner_state({'liner': {'status': 'verified', 'fit': fit,
                                                'padding_cm': data.get('padding_cm'),
                                                'checked_at': at}})
        with self.ledger.transaction(write=True) as book:
            main = book['orders'].get(order_id)
            if main is None:
                raise Rejected('hold-order-not-found', f'no hold order {order_id}', 404)
            main['liner'] = liner
            append_event(book, 'liner-checked', order_id, at, fit=fit)
            released_backups = []
            if fit == 'fits':
                for order in book['orders'].values():
                    if order.get('parent_order_id') == order_id and order['status'] != STATUS_RELEASED:
                        order['status'] = STATUS_RELEASED
                        order['released_at'] = at
                        order['release_reason'] = 'main-liner-fit-verified'
                        released_backups.append(order['order_id'])
                        append_event(book, 'backup-released-after-fit', order['order_id'], at,
                                     parent=order_id)
            return {'main_order_id': order_id, 'liner': liner, 'fit': fit,
                    'released_backup_orders': released_backups,
                    'main_order': {**main}}

    # ------------------------------------------------------------------ backup

    def adjudicate_backup(self, body, *, candidate_resolver=None):
        request = AdjudicationRequest.from_body(body)
        resolver = candidate_resolver if candidate_resolver is not None else self.default_resolver
        with self.ledger.transaction(write=True) as book:
            main = book['orders'].get(request.order_id)
            if main is None:
                raise Rejected('hold-order-not-found',
                               f'no original hold order {request.order_id}', 404)
            if main['status'] in TERMINAL_STATUSES:
                raise Rejected('hold-order-not-active',
                               f'original order {request.order_id} is {main["status"]}', 409)

            interval = request.backup_interval or (int(main['rental_start']), int(main['rental_end']))
            candidates = self._backup_candidates(request, resolver, body)
            evaluations = []
            for candidate in candidates:
                existing_backup = self._find_existing_backup(book, request.order_id,
                                                            candidate['crate_id'], interval, request.at)
                if existing_backup is not None:
                    # A retried adjudication after a timeout must return the slot
                    # that was actually issued on the first decision.
                    append_event(book, 'backup-adjudication-replayed', existing_backup['order_id'],
                                 request.at, parent=request.order_id)
                    return {
                        'decision': GRANTED, 'granted': True, 'code': 'backup-reserved',
                        'message': '备箱单已在首次裁定时实际留位，重试原样返回',
                        'purpose': existing_backup.get('backup_purpose') or 'insurance',
                        'threat': None,
                        'main_order_id': main['order_id'],
                        'backup_order': {**existing_backup, 'replayed': True},
                        'order': {**existing_backup, 'replayed': True},
                        'backup_interval': [interval[0], interval[1]], 'at': request.at,
                        'checks': [{'check': 'idempotent-replay', 'order_id': existing_backup['order_id']}],
                        'evaluations': evaluations, 'replayed': True,
                    }
                decision = evaluate_backup(
                    main_order=main,
                    backup_crate_id=candidate['crate_id'],
                    backup_interval=interval,
                    now=request.at,
                    book=book,
                    upcoming_orders=request.upcoming_orders,
                    liner=request.liner or None,
                    protect_unique_next=request.protect_unique_next,
                )
                evaluations.append(decision.as_dict())
                if not decision.granted:
                    continue
                backup_request = self._build_backup_request(request, main, candidate, interval)
                record = self._insert_order(book, backup_request, candidate['crate_id'],
                                           candidate.get('crate_designation') or main.get('crate_designation'))
                record['liner'] = dict(request.liner) if request.liner else None
                record['backup_purpose'] = decision.purpose
                append_event(book, 'backup-issued', record['order_id'], request.at,
                             parent=main['order_id'], crate_id=record['crate_id'],
                             purpose=decision.purpose, code=decision.code,
                             rental_interval=list(interval))
                report = {
                    'decision': GRANTED,
                    'granted': True,
                    'code': decision.code,
                    'message': decision.message,
                    'purpose': decision.purpose,
                    'threat': decision.threat,
                    'main_order_id': main['order_id'],
                    'backup_order': {**record, 'replayed': False},
                    'order': {**record, 'replayed': False},
                    'backup_interval': [interval[0], interval[1]],
                    'at': request.at,
                    'checks': decision.checks,
                    'evaluations': evaluations,
                }
                return report

            primary = evaluations[0] if evaluations else {
                'decision': 'denied', 'code': 'backup-candidate-required',
                'message': 'no backup candidate was provided', 'threat': None,
                'blockers': [], 'checks': []}
            append_event(book, 'backup-adjudicated-denied', main['order_id'], request.at,
                         code=primary['code'])
            return {
                'decision': 'denied',
                'granted': False,
                'code': primary['code'],
                'message': primary['message'],
                'threat': primary.get('threat'),
                'main_order_id': main['order_id'],
                'backup_order': None,
                'order': None,
                'backup_interval': [interval[0], interval[1]],
                'at': request.at,
                'checks': primary.get('checks', []),
                'evaluations': evaluations,
            }

    def _backup_candidates(self, request, resolver, raw_body):
        if request.backup_crate_id is not None:
            return request.candidate_crates or ({'crate_id': request.backup_crate_id,
                                                 'crate_designation': raw_body.get('crate_designation')},)
        if request.candidate_crates:
            return request.candidate_crates
        if resolver is not None:
            from .contracts import normalize_candidates
            return normalize_candidates(resolver(dict(raw_body) if isinstance(raw_body, dict) else {}))
        raise Rejected('candidate-required',
                       'adjudication needs backup_crate_id or ranked candidates', 422)

    @staticmethod
    def _find_existing_backup(book, main_order_id, crate_id, interval, now):
        for order in book.get('orders', {}).values():
            if order.get('parent_order_id') != main_order_id or order.get('crate_id') != crate_id:
                continue
            if order.get('role') != 'backup' or order['status'] in TERMINAL_STATUSES:
                continue
            if not order_is_effective(order, now):
                continue
            order_interval = (int(order['rental_start']), int(order['rental_end']))
            from .ledger import intervals_overlap
            if intervals_overlap(order_interval, interval):
                return order
        return None

    def _build_backup_request(self, request, main, candidate, interval):
        """Construct the internal HoldRequest for the actually granted backup slot."""
        issued_at = request.at
        if request.backup_hold_until is not None:
            hold_until = request.backup_hold_until
            if hold_until <= issued_at:
                raise Rejected('invalid-deadline', 'backup hold_until must be after adjudication clock')
            ttl = None
            source = 'explicit'
        else:
            ttl = request.backup_ttl_seconds if request.backup_ttl_seconds is not None else 3600
            hold_until = issued_at + ttl
            source = 'ttl'
        from .contracts import HoldRequest
        return HoldRequest(
            order_id=f"backup-{main['order_id']}-{candidate['crate_id']}",
            at=issued_at,
            item_id=main['item_id'],
            role='backup',
            crate_id=candidate['crate_id'],
            rental_start=interval[0],
            rental_end=interval[1],
            hold_until=hold_until,
            hold_ttl_seconds=ttl,
            deadline_source=source,
            parent_order_id=main['order_id'],
            search_request_id=None,
            candidate_crates=(),
            provided=frozenset(),
        )


# --------------------------------------------------------------------------- module helpers

def issue_hold_order(path, body):
    """Convenience entry point for scripts and tests that do not want a desk."""
    return HoldOrderService(path).issue(body)


def create_hold_order(path, body):
    """Alias of :func:`issue_hold_order`."""
    return issue_hold_order(path, body)


# 调用习惯别名：同一套行为的稳定入口。
HoldOrderService.create_order = HoldOrderService.issue
HoldOrderService.create_hold = HoldOrderService.issue
HoldOrderService.create = HoldOrderService.issue
HoldOrderService.place_hold = HoldOrderService.issue
HoldOrderService.book_hold = HoldOrderService.issue
HoldOrderService.reserve = HoldOrderService.issue
HoldOrderService.get_order = HoldOrderService.get
HoldOrderService.hold_order = HoldOrderService.get
HoldOrderService.list_hold_orders = HoldOrderService.list_orders
HoldOrderService.cancel = HoldOrderService.release_order
HoldOrderService.decide_backup = HoldOrderService.adjudicate_backup
