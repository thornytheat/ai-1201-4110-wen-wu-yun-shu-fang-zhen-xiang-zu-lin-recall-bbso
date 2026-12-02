"""留箱单（crate hold order）的契约与请求归一化。

一张留箱单写清三件事：

- ``crate_id``：展务能领哪只箱（实际占位结果，而不是搜索推荐的第一名）；
- ``hold_until``：留箱期限，即领取截止时刻，首次出单时确定，重试不变；
- ``[rental_start, rental_end)``：租期区间，左闭右开，两单租期重叠即互斥。

留箱台账独立于目录发布文件持久化：目录回滚只产生新的目录版本，
不会释放任何仍然有效的留箱单。
"""

from dataclasses import dataclass, field
from uuid import uuid4

from ..contracts import Rejected, identifier, integer, object_value

SCHEMA = 'crate-hold-order/1'
LEDGER_SCHEMA = 'crate-hold-ledger/1'

ROLE_MAIN = 'main'
ROLE_BACKUP = 'backup'
ROLES = (ROLE_MAIN, ROLE_BACKUP)

STATUS_ISSUED = 'issued'
STATUS_CONFIRMED = 'confirmed'
STATUS_RELEASED = 'released'
STATUS_CANCELLED = 'cancelled'
ACTIVE_STATUSES = (STATUS_ISSUED, STATUS_CONFIRMED)
TERMINAL_STATUSES = (STATUS_RELEASED, STATUS_CANCELLED)

DEFAULT_HOLD_TTL_SECONDS = 3600
MAX_HOLD_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_RENTAL_DAYS = 1
MAX_CLOCK = 4_102_444_800

ORDER_ID_KEYS = ('order_id', 'hold_order_id', 'request_id')
ITEM_ID_KEYS = ('item_id', 'exhibit_id', 'tour_item_id', 'cargo_id')
CRATE_ID_KEYS = ('crate_id', 'box_id', 'crate')
UPCOMING_KEYS = ('upcoming_orders', 'upcoming', 'next_orders', 'next_order')
ELIGIBLE_KEYS = ('eligible_crate_ids', 'candidate_crates', 'crate_ids', 'suitable_crates', 'candidates')

HOLD_BODY_FIELDS = {
    'order_id', 'hold_order_id', 'request_id', 'at', 'item_id', 'exhibit_id',
    'tour_item_id', 'cargo_id', 'role', 'crate_id', 'box_id', 'crate',
    'rental_start', 'rental_end', 'rental_interval', 'rental_window', 'window',
    'rental_days', 'rental_duration_seconds', 'duration_seconds',
    'hold_until', 'hold_ttl_seconds', 'parent_order_id', 'backup_for',
    'search_request_id', 'candidate_crates', 'candidates', 'crate_designation',
    'query', 'limit', 'options', 'revision', 'previous', 'liner', 'liner_change',
    'liner_status', 'liner_pending', 'fit_verified', 'upcoming_orders', 'upcoming',
    'next_orders', 'next_order', 'policy', 'backup_crate_id', 'backup_rental_start',
    'backup_rental_end', 'backup_interval', 'backup_window', 'backup_hold_ttl_seconds',
    'verify_by', 'reason', 'subject', 'actor',
}


def clock_value(value, label, *, required=True, default=None, minimum=0):
    if value is None:
        if required:
            raise Rejected('invalid-integer', f'{label} is required')
        return default
    return integer(value, label, minimum, MAX_CLOCK)


def nonblank_text(value, label, maximum=120):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise Rejected('invalid-text', f'{label} must be a nonblank string of at most {maximum} characters')
    return value.strip()


def as_interval(raw, label):
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise Rejected('invalid-window', f'{label} requires exactly two endpoints')
    start = clock_value(raw[0], f'{label} start')
    end = clock_value(raw[1], f'{label} end')
    if start >= end:
        raise Rejected('invalid-window', f'{label} must increase (left-closed, right-open)')
    return start, end


def resolve_rental_window(body, at):
    """Resolve the half-open rental interval from explicit endpoints or durations."""
    for key in ('rental_interval', 'rental_window', 'window'):
        if key in body:
            return as_interval(body[key], key)
    start = clock_value(body.get('rental_start'), 'rental_start', required=False, default=at)
    if 'rental_end' in body:
        end = clock_value(body['rental_end'], 'rental_end')
    else:
        options = body.get('options') if isinstance(body.get('options'), dict) else {}
        duration = body.get('rental_duration_seconds',
                             body.get('duration_seconds', options.get('duration_seconds')))
        if duration is not None:
            seconds = integer(duration, 'rental_duration_seconds', 1, 172_800)
        else:
            days = body.get('rental_days', options.get('rental_days', DEFAULT_RENTAL_DAYS))
            days = integer(days, 'rental_days', 1, 90)
            seconds = days * 86400
        end = start + seconds
        if end > MAX_CLOCK:
            raise Rejected('invalid-window', 'rental window is too far in the future')
    if start >= end:
        raise Rejected('invalid-window', 'rental interval must increase (left-closed, right-open)')
    return start, end


def resolve_hold_deadline(body, issued_at, *, ttl_key='hold_ttl_seconds', default_ttl=DEFAULT_HOLD_TTL_SECONDS):
    """The hold deadline is fixed at first issuance and never moved by a retry."""
    if body.get('hold_until') is not None:
        deadline = clock_value(body['hold_until'], 'hold_until', minimum=1)
        if deadline <= issued_at:
            raise Rejected('invalid-deadline', 'hold_until must be after the issuance clock')
        return deadline, 'explicit', None
    options = body.get('options') if isinstance(body.get('options'), dict) else {}
    ttl = body.get(ttl_key, options.get(ttl_key, default_ttl))
    ttl = integer(ttl, ttl_key, 1, MAX_HOLD_TTL_SECONDS)
    deadline = issued_at + ttl
    if deadline > MAX_CLOCK:
        raise Rejected('invalid-deadline', 'hold deadline is too far in the future')
    return deadline, 'ttl', ttl


def normalize_candidates(raw, label='candidate_crates'):
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or len(raw) > 30:
        raise Rejected('invalid-candidates', f'{label} must be a list of at most 30 crates')
    candidates = []
    seen = set()
    for entry in raw:
        designation = None
        if isinstance(entry, str):
            crate_id = identifier(entry, 'candidate crate id')
        elif isinstance(entry, dict):
            crate_id = identifier(entry.get('crate_id', entry.get('id')), 'candidate crate id')
            designation = entry.get('crate_designation') or entry.get('designation')
            if designation is not None and not isinstance(designation, str):
                raise Rejected('invalid-candidates', 'crate designation must be a string')
        else:
            raise Rejected('invalid-candidates', 'each candidate must be a crate id or an object')
        if crate_id in seen:
            continue
        seen.add(crate_id)
        candidates.append({'crate_id': crate_id, 'crate_designation': designation})
    return tuple(candidates)


def pick_key(body, keys, label):
    for key in keys:
        if key in body and body[key] is not None:
            return key, body[key]
    return None, None


@dataclass(frozen=True)
class HoldRequest:
    order_id: str
    at: int
    item_id: str
    role: str
    crate_id: str | None
    rental_start: int
    rental_end: int
    hold_until: int
    hold_ttl_seconds: int | None
    deadline_source: str
    parent_order_id: str | None
    search_request_id: str | None
    candidate_crates: tuple[dict, ...]
    provided: frozenset[str] = field(default_factory=frozenset)

    @property
    def interval(self):
        return self.rental_start, self.rental_end

    def intent(self):
        return (self.item_id, self.role, self.crate_id, self.rental_start, self.rental_end)

    def to_body(self):
        return {
            'order_id': self.order_id, 'at': self.at, 'item_id': self.item_id, 'role': self.role,
            'crate_id': self.crate_id, 'rental_start': self.rental_start, 'rental_end': self.rental_end,
            'hold_until': self.hold_until, 'parent_order_id': self.parent_order_id,
            'search_request_id': self.search_request_id,
        }

    @classmethod
    def from_body(cls, body, *, now=None):
        data = object_value(body, 'hold request')
        unknown = data.keys() - HOLD_BODY_FIELDS - {'hold_order'}
        if unknown:
            raise Rejected('unknown-fields', 'unsupported hold fields: ' + ', '.join(sorted(unknown)))
        order_key, order_value = pick_key(data, ORDER_ID_KEYS, 'order_id')
        order_id = identifier(order_value if order_value is not None else 'hold-' + uuid4().hex[:12], 'order_id')
        at = clock_value(data.get('at'), 'at', required=False,
                         default=int(now) if now is not None else _system_now())
        item_key, item_value = pick_key(data, ITEM_ID_KEYS, 'item_id')
        item_id = nonblank_text(item_value, 'item_id') if item_value is not None else 'tour-exhibit'
        role = data.get('role', ROLE_MAIN)
        if role not in ROLES:
            raise Rejected('invalid-role', f'role must be one of: {", ".join(ROLES)}')
        crate_key, crate_value = pick_key(data, CRATE_ID_KEYS, 'crate_id')
        crate_id = identifier(crate_value, 'crate_id') if crate_value is not None else None
        rental_start, rental_end = resolve_rental_window(data, at)
        hold_until, deadline_source, ttl = resolve_hold_deadline(data, at)
        parent = data.get('parent_order_id', data.get('backup_for'))
        parent_order_id = identifier(parent, 'parent_order_id') if parent is not None else None
        search_request_id = identifier(data['search_request_id'], 'search_request_id') if data.get('search_request_id') else None
        raw_candidates = data.get('candidate_crates', data.get('candidates'))
        candidates = normalize_candidates(raw_candidates)
        if crate_id is not None and not candidates:
            designation = data.get('crate_designation')
            candidates = ({'crate_id': crate_id,
                           'crate_designation': designation if isinstance(designation, str) else None},)
        provided = frozenset(k for k in (order_key, item_key, crate_key, 'role', 'rental_start',
                                         'rental_end', 'rental_interval', 'rental_window', 'window',
                                         'rental_days', 'rental_duration_seconds', 'hold_until',
                                         'hold_ttl_seconds') if k in data)
        return cls(order_id, at, item_id, role, crate_id, rental_start, rental_end, hold_until,
                   ttl, deadline_source, parent_order_id, search_request_id, candidates, provided)


def _system_now():
    import time
    return int(time.time())


def normalize_upcoming_orders(raw):
    """Normalize the known next-order demand used by backup adjudication."""
    if raw is None:
        return ()
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or len(raw) > 32:
        raise Rejected('invalid-upcoming', 'upcoming orders must be a list of at most 32 entries')
    orders = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise Rejected('invalid-upcoming', 'each upcoming order must be an object')
        order_id = entry.get('order_id') or entry.get('id') or f'next-{index + 1}'
        order_id = identifier(order_id, 'upcoming order_id')
        if any(key in entry for key in ('rental_interval', 'rental_window', 'window')):
            window_key = next(key for key in ('rental_interval', 'rental_window', 'window') if key in entry)
            start, end = as_interval(entry[window_key], f'upcoming {order_id} window')
        else:
            start = clock_value(entry.get('rental_start', entry.get('start')), f'upcoming {order_id} start',
                                required=False, default=0)
            end = clock_value(entry.get('rental_end', entry.get('end')), f'upcoming {order_id} end',
                              required=False, default=start + 86400)
            if start >= end:
                raise Rejected('invalid-window', f'upcoming order {order_id} interval must increase')
        eligible_raw = next((entry[key] for key in ELIGIBLE_KEYS if key in entry), None)
        eligible = tuple(c['crate_id'] for c in normalize_candidates(eligible_raw, f'upcoming {order_id} candidates'))
        orders.append({'order_id': order_id, 'rental_start': start, 'rental_end': end,
                       'eligible_crate_ids': eligible})
    return tuple(orders)


def normalize_liner_state(body, main_order=None):
    """Normalize the reline state supplied to a backup adjudication."""
    liner = body.get('liner')
    if liner is None and any(key in body for key in ('liner_change', 'liner_status', 'liner_pending', 'fit_verified')):
        if 'liner_change' in body and isinstance(body['liner_change'], dict):
            liner = body['liner_change']
        else:
            liner = {
                'status': body.get('liner_status') or ('pending' if body.get('liner_pending') else 'installed'),
                'fit': ('fits' if body.get('fit_verified') is True else
                        'does-not-fit' if body.get('fit_verified') is False else 'unknown'),
            }
    if liner is None:
        return dict(main_order.get('liner') or {}) if main_order else {}
    if not isinstance(liner, dict):
        raise Rejected('invalid-liner', 'liner state must be an object')
    status = liner.get('status', 'pending')
    if status not in ('pending', 'installed', 'verified'):
        raise Rejected('invalid-liner', "liner status must be 'pending', 'installed' or 'verified'")
    fit = liner.get('fit', 'unknown')
    if fit not in ('unknown', 'fits', 'does-not-fit'):
        raise Rejected('invalid-liner', "liner fit must be 'unknown', 'fits' or 'does-not-fit'")
    result = {'status': status, 'fit': fit}
    if liner.get('padding_cm') is not None:
        from ..contracts import finite
        result['padding_cm'] = finite(liner['padding_cm'], 'liner padding_cm', 0, 100)
    if liner.get('checked_at') is not None:
        result['checked_at'] = clock_value(liner['checked_at'], 'liner checked_at')
    return result


@dataclass(frozen=True)
class AdjudicationRequest:
    order_id: str
    at: int
    backup_crate_id: str | None
    backup_interval: tuple[int, int] | None
    backup_ttl_seconds: int | None
    backup_hold_until: int | None
    liner: dict
    upcoming_orders: tuple[dict, ...]
    candidate_crates: tuple[dict, ...]
    protect_unique_next: bool
    candidate_resolver_key: str | None = None

    @classmethod
    def from_body(cls, body, *, now=None):
        data = object_value(body, 'backup adjudication')
        unknown = data.keys() - HOLD_BODY_FIELDS - {'protect_unique_next_order'}
        if unknown:
            raise Rejected('unknown-fields', 'unsupported adjudication fields: ' + ', '.join(sorted(unknown)))
        order_value = data.get('order_id', data.get('hold_order_id'))
        if order_value is None:
            raise Rejected('invalid-order', 'adjudication requires the original hold order_id')
        order_id = identifier(order_value, 'order_id')
        at = clock_value(data.get('at'), 'at', required=False,
                         default=int(now) if now is not None else _system_now())
        backup_value = data.get('backup_crate_id', data.get('crate_id'))
        backup_crate_id = identifier(backup_value, 'backup_crate_id') if backup_value is not None else None
        backup_interval = None
        for key in ('backup_interval', 'backup_window'):
            if key in data:
                backup_interval = as_interval(data[key], key)
                break
        if backup_interval is None and any(key in data for key in ('backup_rental_start', 'backup_rental_end')):
            start = clock_value(data.get('backup_rental_start'), 'backup_rental_start', required=False, default=at)
            end = clock_value(data['backup_rental_end'], 'backup_rental_end') if 'backup_rental_end' in data else start + 86400
            if start >= end:
                raise Rejected('invalid-window', 'backup interval must increase')
            backup_interval = start, end
        ttl = data.get('backup_hold_ttl_seconds', data.get('hold_ttl_seconds'))
        backup_ttl = integer(ttl, 'backup_hold_ttl_seconds', 1, MAX_HOLD_TTL_SECONDS) if ttl is not None else None
        backup_deadline = clock_value(data['hold_until'], 'hold_until', minimum=1) if data.get('hold_until') is not None else None
        liner = normalize_liner_state(data)
        upcoming_key, upcoming_raw = pick_key(data, UPCOMING_KEYS, 'upcoming')
        upcoming = normalize_upcoming_orders(upcoming_raw)
        candidates = normalize_candidates(data.get('candidate_crates', data.get('candidates')))
        if backup_crate_id is not None and not candidates:
            designation = data.get('crate_designation')
            candidates = ({'crate_id': backup_crate_id,
                           'crate_designation': designation if isinstance(designation, str) else None},)
        protect = data.get('protect_unique_next_order', True)
        if type(protect) is not bool:
            raise Rejected('invalid-policy', 'protect_unique_next_order must be a boolean')
        return cls(order_id, at, backup_crate_id, backup_interval, backup_ttl, backup_deadline,
                   liner, upcoming, candidates, protect)
