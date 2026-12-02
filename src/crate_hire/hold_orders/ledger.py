"""留箱台账存储：加锁、临时文件 + 原子替换的 JSON。

与目录台账（``crate_turnovers.index_storage.CatalogFile``）同样的持久化约定，
但使用独立文件，目录发布与回滚不会改写留箱台账。进程内再用一把
``RLock`` 把"冲突检查 + 占位写入"收进同一个临界区，保证线程并发提交时
一只箱不会被两张租期重叠的单同时留下。
"""

from contextlib import contextmanager
from fcntl import flock, LOCK_EX, LOCK_SH
from pathlib import Path
from tempfile import NamedTemporaryFile
import os
import threading

from ..contracts import decode, encode
from .contracts import LEDGER_SCHEMA


def new_hold_book():
    return {'schema': LEDGER_SCHEMA, 'seq': 0, 'orders': {}, 'events': []}


class HoldLedgerFile:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.suffix:
            self.lock_path = self.path.with_suffix(self.path.suffix + '.lock')
        else:
            self.lock_path = self.path.with_name(self.path.name + '.lock')
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def locked(self, write=False):
        with self.lock_path.open('a+') as lock_handle:
            flock(lock_handle.fileno(), LOCK_EX if write else LOCK_SH)
            if self.path.exists():
                book = decode(self.path.read_text(encoding='utf-8'))
                if not isinstance(book, dict) or 'orders' not in book:
                    raise ValueError('hold ledger file is not a valid hold book')
            else:
                book = new_hold_book()
            yield book
            if write:
                self.persist(book)

    def persist(self, book):
        scratch = None
        try:
            with NamedTemporaryFile('w', dir=self.path.parent, prefix='.hold-',
                                   delete=False, encoding='utf-8') as output:
                scratch = Path(output.name)
                output.write(encode(book))
                output.flush()
                os.fsync(output.fileno())
            scratch.replace(self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)


class HoldLedger:
    """线程安全的留箱台账句柄；每个服务实例一把进程内锁，文件锁跨进程生效。"""

    def __init__(self, path):
        self.file = HoldLedgerFile(path)
        self.thread_lock = threading.RLock()

    @contextmanager
    def transaction(self, write=True):
        with self.thread_lock:
            with self.file.locked(write=write) as book:
                yield book


def intervals_overlap(left, right):
    """Half-open intervals [start, end) overlap iff neither ends before the other starts."""
    left_start, left_end = left
    right_start, right_end = right
    return left_start < right_end and right_start < left_end


def order_is_effective(order, now):
    """An issued ticket past its pickup deadline has lapsed; confirmed tickets remain held."""
    status = order.get('status')
    if status in ('released', 'cancelled'):
        return False
    if status == 'issued' and now is not None and int(order.get('hold_until', 0)) <= int(now):
        return False
    return status in ('issued', 'confirmed')


def blocking_orders(book, crate_id, interval, now, *, exclude_order_id=None):
    """All effective tickets on ``crate_id`` whose rental interval overlaps ``interval``."""
    blockers = []
    for order in book.get('orders', {}).values():
        if order.get('crate_id') != crate_id:
            continue
        if exclude_order_id is not None and order.get('order_id') == exclude_order_id:
            continue
        if not order_is_effective(order, now):
            continue
        order_interval = (int(order['rental_start']), int(order['rental_end']))
        if intervals_overlap(order_interval, interval):
            blockers.append(order)
    return sorted(blockers, key=lambda order: (int(order['issued_at']), order['order_id']))


def append_event(book, action, order_id, at, **details):
    event = {'seq': len(book.get('events', [])) + 1, 'at': int(at), 'action': action,
            'order_id': order_id}
    event.update({key: value for key, value in details.items() if value is not None})
    book.setdefault('events', []).append(event)
    return event
