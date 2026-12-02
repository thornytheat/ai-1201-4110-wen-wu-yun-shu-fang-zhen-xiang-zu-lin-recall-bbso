"""备箱裁定策略（"由系统裁定是否给原单留备箱，以实际留位出单"）。

场景：原单的主箱临装车要换衬，换好前净尺寸不确定，展品可能放不下。
多留一只备箱能保住这趟车，但下一张单可能只剩这只备箱合用。

裁定是纯函数，输入台账现状与已知的下一单需求，输出确定性结论：

- ``main-liner-fit-verified``：换衬后已确认主箱放得下，无需备箱；
- ``backup-crate-already-held``：候选备箱在重叠租期上已有有效留箱；
- ``backup-unique-for-upcoming-order``：下一单在重叠租期内只剩这只箱
  实际可用，备箱保险不得挤占下一单的唯一合用箱；
- ``backup-reserved``：可以出备箱单（``insurance`` 换衬不确定，或
  ``replacement`` 换衬后确认主箱放不下）。

只有结论为 ``granted`` 时，服务层才在台账里真正写入一张备箱单；
``denied`` 不产生任何占位——推荐与出单都以实际留位为准。
"""

from dataclasses import dataclass, field

from .ledger import blocking_orders, intervals_overlap

GRANTED = 'granted'
DENIED = 'denied'

CODE_MAIN_FIT_VERIFIED = 'main-liner-fit-verified'
CODE_BACKUP_HELD = 'backup-crate-already-held'
CODE_UNIQUE_NEXT = 'backup-unique-for-upcoming-order'
CODE_BACKUP_RESERVED = 'backup-reserved'
CODE_MAIN_FIT_FAILED = 'main-liner-fit-failed'


@dataclass(frozen=True)
class BackupDecision:
    decision: str
    code: str
    message: str
    purpose: str | None = None
    threat: dict | None = None
    blockers: tuple[dict, ...] = field(default_factory=tuple)
    checks: tuple[dict, ...] = field(default_factory=tuple)

    @property
    def granted(self):
        return self.decision == GRANTED

    def as_dict(self):
        return {
            'decision': self.decision,
            'code': self.code,
            'message': self.message,
            'purpose': self.purpose,
            'threat': self.threat,
            'blockers': [{'order_id': o['order_id'], 'crate_id': o['crate_id'],
                          'rental_interval': [o['rental_start'], o['rental_end']]}
                         for o in self.blockers],
            'checks': list(self.checks),
        }


def find_unique_next_demand(upcoming_orders, backup_crate_id, backup_interval, book, now):
    """Return the upcoming order that uniquely depends on ``backup_crate_id``.

    Uniqueness is judged against both the caller-supplied suitable list and the
    actual ledger occupancy: a box that another effective hold already occupies
    is not an available alternative.
    """
    for upcoming in upcoming_orders:
        window = (int(upcoming['rental_start']), int(upcoming['rental_end']))
        if not intervals_overlap(window, backup_interval):
            continue
        eligible = tuple(upcoming.get('eligible_crate_ids', ()))
        if backup_crate_id not in eligible:
            continue
        free = []
        for crate_id in eligible:
            blockers = blocking_orders(book, crate_id, window, now)
            if not blockers:
                free.append(crate_id)
        if len(free) == 1 and free[0] == backup_crate_id:
            return {
                'order_id': upcoming['order_id'],
                'rental_interval': [window[0], window[1]],
                'eligible_crate_ids': list(eligible),
                'only_available_crate': backup_crate_id,
            }
    return None


def evaluate_backup(*, main_order, backup_crate_id, backup_interval, now, book,
                    upcoming_orders=(), liner=None, protect_unique_next=True):
    """Pure adjudication for one candidate backup crate."""
    checks = []

    liner_state = liner or main_order.get('liner') or {}
    liner_status = liner_state.get('status', 'pending')
    liner_fit = liner_state.get('fit', 'unknown')
    checks.append({'check': 'main-liner-state', 'status': liner_status, 'fit': liner_fit})

    # 1) 换衬完成且主箱确认放得下：备箱没有存在必要。
    if liner_fit == 'fits' or (liner_status == 'verified' and liner_fit != 'does-not-fit'):
        return BackupDecision(
            DENIED, CODE_MAIN_FIT_VERIFIED,
            '主箱换衬后已确认展品可容纳，不再预留备箱',
            checks=tuple(checks))

    main_failed = liner_fit == 'does-not-fit'
    if main_failed:
        checks.append({'check': 'main-fit-after-relining', 'result': 'does-not-fit'})

    # 2) 候选备箱在目标租期上是否已被有效留箱占用（含主单本身就落在该箱的情形）。
    blockers = tuple(blocking_orders(book, backup_crate_id, backup_interval, now))
    checks.append({'check': 'backup-occupancy', 'blocking_orders': len(blockers)})
    if blockers:
        return BackupDecision(
            DENIED, CODE_BACKUP_HELD,
            f'备箱 {backup_crate_id} 在重叠租期上已有有效留箱单',
            blockers=blockers, checks=tuple(checks))

    # 3) 下一单是否只剩这只箱合用（且租期重叠）。换衬已确认失败时备箱是
    #    保车的必需替换，不再因下一单的稀缺信号驳回；不确定情形下优先保护下一单。
    threat = find_unique_next_demand(upcoming_orders, backup_crate_id, backup_interval, book, now)
    checks.append({'check': 'unique-next-demand', 'threat': threat})
    if threat is not None and protect_unique_next and not main_failed:
        return BackupDecision(
            DENIED, CODE_UNIQUE_NEXT,
            f"下一单 {threat['order_id']} 在重叠租期内只剩 {backup_crate_id} 合用，"
            '系统不为不确定的换衬保险挤占该箱',
            threat=threat, checks=tuple(checks))

    purpose = 'replacement' if main_failed else 'insurance'
    message = ('主箱换衬后确认放不下，备箱作为替换箱实际留位' if main_failed
               else '主箱换衬结果未明，且无下一单独占该备箱，准予预留备箱')
    checks.append({'check': 'adjudication', 'outcome': GRANTED, 'purpose': purpose})
    return BackupDecision(GRANTED, CODE_BACKUP_RESERVED, message,
                          purpose=purpose, threat=threat, checks=tuple(checks))
