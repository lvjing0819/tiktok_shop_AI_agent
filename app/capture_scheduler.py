"""Project-owned, durable scheduling for the lossless order/finance captures.

Only fixed trusted CLI entry points run here. Model work and these potentially
long reads have separate processes; business acceptance rules stay in captures.
"""
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo
from sqlalchemy import select
from dotenv import load_dotenv
from app import store, analytics_sources as source

ROOT = Path(__file__).resolve().parents[1]
SYSTEM = '__capture_system__'
ZONE = ZoneInfo('Asia/Shanghai')
LEASE = 120
KINDS = ('orders', 'finance', 'affiliate')
TERMINAL = ('completed', 'completed_with_reviews', 'needs_review')
logger = logging.getLogger(__name__)


def next_daily(now, hour):
    local = datetime.fromtimestamp(now, ZONE)
    noon = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    return (noon if noon > local else noon + timedelta(days=1)).timestamp()


def next_noon(now):return next_daily(now, 12)

def next_cycle(kind, now):
    return next_daily(now, 6 if kind == 'affiliate' else 12)


def capture_state(workspace, shop_id, kind):
    if kind == 'affiliate':
        from app.order_ledger import digest
        return store.get(digest([workspace, shop_id, 'affiliate_history']), 'affiliate_order_capture', workspace)
    prefix = 'order_capture_v1' if kind == 'orders' else 'finance_capture_v1'
    record_kind = 'order_capture' if kind == 'orders' else 'finance_capture'
    return store.get(source.key(prefix, workspace, shop_id), record_kind, workspace)


def schedules():
    with store.db() as conn:
        return [(workspace, json.loads(payload)) for workspace, payload in conn.execute(
            select(store.records.c.shop, store.records.c.payload).where(store.records.c.kind == 'capture_schedule'))]


def bootstrap(now, kinds=KINDS):
    """New authorizations join automatically; existing next-at survives restart."""
    with store.db() as conn:
        workspaces = [w for w, in conn.execute(select(store.records.c.shop).distinct())
            if w != SYSTEM and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', w)]
    allowed = set()
    for workspace in workspaces:
        try:
            shops = source.shops(workspace)
        except Exception:
            logger.warning('capture_authorization_listing_unavailable')
            identity = source.key('capture_authorization_listing', workspace)
            previous = store.get(identity, 'capture_sync_alert', workspace)
            if not previous or previous['status'] != 'active':
                store.save({**(previous or {}), 'id': identity, 'schedule_id': None, 'shop_id': None, 'kind': 'authorization',
                    'code': 'AUTHORIZATION_LISTING_FAILED', 'detail': {}, 'status': 'active', 'created_at': now, 'resolved_at': None},
                    'capture_sync_alert', workspace)
            continue
        authorization_alert = store.get(source.key('capture_authorization_listing', workspace), 'capture_sync_alert', workspace)
        if authorization_alert and authorization_alert['status'] == 'active':
            authorization_alert.update(status='resolved', resolved_at=now)
            store.save(authorization_alert, 'capture_sync_alert', workspace)
        for shop in shops:
            for kind in kinds:
                identity = source.key('project_capture', workspace, shop['id'], kind)
                allowed.add((workspace, identity))
                state = capture_state(workspace, shop['id'], kind)
                with store.db(write=True) as conn:
                    if store.get(identity, 'capture_schedule', workspace, conn):
                        continue
                    if not state or state['status'] not in TERMINAL:
                        due = now  # Initial history or a previously interrupted capture.
                    elif kind == 'orders':
                        due = state['watermark'] + 4 * 3600
                    else:
                        due = next_cycle(kind, now)
                    store.put(conn, 'capture_schedule', {'id': identity, 'shop_id': shop['id'],
                        'kind': kind, 'timezone': 'Asia/Shanghai', 'enabled': True,
                        'status': 'idle', 'next_at': due, 'attempts': 0, 'cycle_at': None,
                        'created_at': now}, workspace)
    return allowed


def claim(kind, owner, allowed, now):
    with store.db(write=True) as conn:
        conn.execute(select(store.records.c.id).where(store.records.c.kind == 'capture_family',
            store.records.c.shop == SYSTEM, store.records.c.id == kind).with_for_update()).first()
        family = store.get(kind, 'capture_family', SYSTEM, conn)
        if family and family.get('lease_until', 0) > now:
            return None
        candidates = [(w, s) for w, s in schedules_in(conn) if s['kind'] == kind and s.get('enabled')
            and (w, s['id']) in allowed and s['next_at'] <= now and s.get('lease_until', 0) <= now]
        if not candidates:
            return None
        workspace, cfg = min(candidates, key=lambda p: (p[1]['next_at'], p[1]['id']))
        recovered_start = cfg.get('recovered_start') or (cfg.get('attempt_started_at') if cfg.get('status') == 'running' else None)
        if cfg.get('cycle_at') is None:
            cfg.update(cycle_at=cfg['next_at'], attempts=0)
        token = str(uuid4())
        cfg.update(status='running', token=token, owner=owner, lease_until=now + LEASE,
            attempt_started_at=now, attempts=cfg.get('attempts', 0) + 1, recovered_start=recovered_start)
        from app import capture_progress
        capture_progress.started(conn, workspace, cfg, now)
        store.put(conn, 'capture_schedule', cfg, workspace)
        store.put(conn, 'capture_family', {'id': kind, 'token': token, 'lease_until': now + LEASE}, SYSTEM)
        return workspace, cfg


def schedules_in(conn):
    return [(w, json.loads(p)) for w, p in conn.execute(select(store.records.c.shop, store.records.c.payload)
        .where(store.records.c.kind == 'capture_schedule').with_for_update())]


def owned(conn, workspace, cfg):
    conn.execute(select(store.records.c.id).where(store.records.c.kind == 'capture_family',
        store.records.c.shop == SYSTEM, store.records.c.id == cfg['kind']).with_for_update()).first()
    family = store.get(cfg['kind'], 'capture_family', SYSTEM, conn)
    current = store.get(cfg['id'], 'capture_schedule', workspace, conn)
    return current if current and family and current.get('token') == family.get('token') == cfg['token'] else None


def renew(workspace, cfg, now):
    with store.db(write=True) as conn:
        current = owned(conn, workspace, cfg)
        if not current:
            return False
        current['lease_until'] = now + LEASE
        store.put(conn, 'capture_schedule', current, workspace)
        store.put(conn, 'capture_family', {'id': cfg['kind'], 'token': cfg['token'], 'lease_until': now + LEASE}, SYSTEM)
    return True


def lock_busy(kind):
    folder = ROOT / 'work' / {'orders':'order-capture','finance':'finance-capture','affiliate':'affiliate-orders'}[kind]
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'sync.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
        return False


def command(workspace, cfg, state):
    args = [sys.executable, str(ROOT / 'scripts' / {'orders':'sync_orders.py','finance':'sync_finance.py','affiliate':'sync_affiliate_orders.py'}[cfg['kind']]),
        '--workspace=' + workspace, '--shop=' + cfg['shop_id']]
    if cfg['kind'] == 'finance':
        if state and state['status'] not in TERMINAL and state.get('raw_only'):
            raise ValueError('OTHER_MODE_UNFINISHED')
        if not state or state['status'] in TERMINAL:
            args.append('--refresh')
    return args


def alert(conn, workspace, cfg, code, detail, now):
    identity = source.key(cfg['id'], code, detail)
    previous = store.get(identity, 'capture_sync_alert', workspace, conn)
    if not previous or previous['status'] != 'active':
        store.put(conn, 'capture_sync_alert', {**(previous or {}), 'id': identity, 'schedule_id': cfg['id'], 'shop_id': cfg['shop_id'],
            'kind': cfg['kind'], 'code': code, 'detail': detail, 'status': 'active', 'created_at': now, 'resolved_at': None}, workspace)
    return identity



def completed_proof(cfg, state):
    if not state or state.get('status') not in TERMINAL or cfg['kind'] == 'finance' and state.get('raw_only'):
        return False
    started = cfg.get('recovered_start') or cfg['attempt_started_at']
    if state.get('finished_at', 0) >= started:
        return True
    if cfg['kind'] in ('finance', 'affiliate'):
        return state.get('to_time', 0) >= cfg['cycle_at']
    return state.get('watermark', 0) + 4 * 3600 > cfg['cycle_at']


def finish(workspace, cfg, returncode, now, *, reason=None):
    state = capture_state(workspace, cfg['shop_id'], cfg['kind'])
    status = state.get('status') if state else None
    good = reason is None and completed_proof(cfg, state)
    with store.db(write=True) as conn:
        current = owned(conn, workspace, cfg)
        if not current:
            return False
        if reason not in ('BUSY', 'SHUTDOWN'):
            current['recovered_start'] = None
        elif reason == 'SHUTDOWN':
            current['recovered_start'] = cfg['attempt_started_at']
        if reason in ('BUSY', 'SHUTDOWN'):
            current.update(status='waiting' if reason == 'BUSY' else 'retry', next_at=now + (30 if reason == 'BUSY' else 0),
                attempts=max(0, current['attempts'] - 1), last_error=reason)
        elif good:
            attention = status in ('completed_with_reviews', 'needs_review')
            current.update(status='attention' if attention else 'completed', last_completed_at=now,
                last_result=status, last_error=None)
            if not attention:
                current['last_clean_at'] = now
                for item in store.list_records('capture_sync_alert', workspace):
                    if item['schedule_id'] == cfg['id'] and item['status'] == 'active':
                        item.update(status='resolved', resolved_at=now)
                        store.put(conn, 'capture_sync_alert', item, workspace)
            else:
                events = sorted(d['id'] for d in store.list_records('affiliate_order_decision' if cfg['kind']=='affiliate' else 'financial_decision', workspace)
                    if d.get('shop_id') == cfg['shop_id'] and d['status'] in ('pending', 'approved_pending_recheck'))
                current['alert_id'] = alert(conn, workspace, cfg, 'AFFILIATE_REVIEW_REQUIRED' if cfg['kind']=='affiliate' else 'FINANCE_REVIEW_REQUIRED', {'decision_ids': events}, now)
            current.update(next_at=(state['watermark'] + 4 * 3600 if cfg['kind'] == 'orders' else
                now if state['to_time'] < current['cycle_at'] else next_cycle(cfg['kind'], now)), attempts=0)
            # Old interrupted finance can finish before a newer noon cutoff;
            # the next tick starts a fresh read for that same requested cycle.
            if cfg['kind'] == 'orders' or state['to_time'] >= current['cycle_at']:
                current['cycle_at'] = None
        elif status == 'conflict' or reason == 'OTHER_MODE_UNFINISHED':
            detail = {k: state.get(k) for k in ('business_key', 'table', 'changed_fields')} if state else {}
            code = reason or 'ORDER_REVIEW_REQUIRED'
            current.update(status='blocked', last_result=status, last_error=code,
                next_at=next_cycle(cfg['kind'], now) if cfg['kind'] in ('finance','affiliate') else now + 4 * 3600, cycle_at=None, attempts=0)
            current['alert_id'] = alert(conn, workspace, cfg, code, detail, now)
        else:
            exhausted = current['attempts'] >= 3
            code = reason or 'CAPTURE_FAILED'
            current.update(status='failed' if exhausted else 'retry', last_result=status, last_error=code,
                next_at=(next_cycle(cfg['kind'], now) if cfg['kind'] in ('finance','affiliate') else now + 4 * 3600) if exhausted else now + 300)
            current['alert_id'] = alert(conn, workspace, cfg, code, {}, now)
            if exhausted:
                current.update(cycle_at=None, attempts=0)
        current.update(lease_until=0, token=None, updated_at=now)
        from app import capture_progress
        capture_progress.finished(conn, workspace, cfg, current, state, good, reason, now)
        store.put(conn, 'capture_schedule', current, workspace)
        store.put(conn, 'capture_family', {'id': cfg['kind'], 'token': None, 'lease_until': 0}, SYSTEM)
    return True


class Scheduler:
    def __init__(self, kinds=KINDS):
        if not kinds or any(k not in KINDS for k in kinds):raise ValueError('未开放此捕获类型')
        self.kinds=tuple(kinds)
        self.owner = str(uuid4())
        self.active = {}
        self.allowed = set()
        self.bootstrapped_at = None
        self.beat_at = 0
        self.started_at = time.time()

    def tick(self, now=None):
        now = time.time() if now is None else now
        if self.bootstrapped_at is None or now - self.bootstrapped_at >= 60:
            self.allowed = bootstrap(now, self.kinds)
            self.bootstrapped_at = now
        if now - self.beat_at >= 15:
            store.save({'id': self.owner, 'pid': os.getpid(), 'heartbeat_at': now, 'started_at': self.started_at,
                'progress_protocol': 'retry-progress-v1', 'capture_kinds':list(self.kinds),
                'affiliate_policy':__import__('app.affiliate_orders',fromlist=['POLICY']).POLICY,
                'enabled': os.getenv('CAPTURE_SCHEDULER_ENABLED', '1') != '0'}, 'capture_service', SYSTEM)
            self.beat_at = now
        for kind, item in list(self.active.items()):
            workspace, cfg, child, log, due = item
            if child.poll() is not None:
                if not finish(workspace, cfg, child.returncode, now, reason='BUSY' if child.returncode and lock_busy(kind) else None):
                    logger.warning('capture_completion_lease_lost')
                log.close(); del self.active[kind]
            elif now >= due:
                if not renew(workspace, cfg, now):
                    self.terminate(child); log.close(); del self.active[kind]
                else:
                    self.active[kind] = (workspace, cfg, child, log, now + 15)
        if os.getenv('CAPTURE_SCHEDULER_ENABLED', '1') == '0':
            return
        for kind in self.kinds:
            if kind in self.active:
                continue
            selected = claim(kind, self.owner, self.allowed, now)
            if not selected:
                continue
            workspace, cfg = selected
            if lock_busy(kind):
                finish(workspace, cfg, None, now, reason='BUSY'); continue
            state = capture_state(workspace, cfg['shop_id'], kind)
            if completed_proof(cfg, state):
                finish(workspace, cfg, 0, now); continue
            try:
                args = command(workspace, cfg, state)
            except ValueError:
                finish(workspace, cfg, None, now, reason='OTHER_MODE_UNFINISHED'); continue
            log = None
            try:
                folder = ROOT / 'work' / 'capture-scheduler'; folder.mkdir(parents=True, exist_ok=True)
                fd = os.open(folder / (cfg['token'] + '.log'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                log = os.fdopen(fd, 'wb')
                child = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                self.active[kind] = (workspace, cfg, child, log, now + 15)
            except Exception:
                if log:
                    log.close()
                finish(workspace, cfg, None, now, reason='CAPTURE_START_FAILED')
                logger.error('capture_start_failed')

    @staticmethod
    def terminate(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait(timeout=5)

    def close(self):
        for workspace, cfg, child, log, _ in self.active.values():
            self.terminate(child); log.close()
            try:
                finish(workspace, cfg, None, time.time(), reason='SHUTDOWN')
            except Exception:
                logger.error('capture_shutdown_checkpoint_unavailable')
        self.active.clear()
        store.save({'id': self.owner, 'heartbeat_at': 0, 'stopped_at': time.time(), 'enabled': False}, 'capture_service', SYSTEM)


def main():
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--affiliate-only',action='store_true')
    args=parser.parse_args()
    load_dotenv(ROOT / '.env')
    os.chdir(ROOT)
    logging.basicConfig(level=logging.INFO)
    def stop(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    lock=None
    if args.affiliate_only:
        folder=ROOT/'work'/'affiliate-orders';folder.mkdir(parents=True,exist_ok=True)
        lock=(folder/'scheduler.lock').open('a')
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:lock.close();return
    service = Scheduler(('affiliate',) if args.affiliate_only else KINDS)
    from app import runtime_health
    runtime_health.start('capture',{'capture_kinds':list(service.kinds)})
    try:
        while True:
            try:
                service.tick()
                if not args.affiliate_only:
                    from app import order_financial_summary
                    order_financial_summary.tick()
            except Exception:
                logger.error('capture_scheduler_tick_failed')
            time.sleep(5)
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
        runtime_health.stop('capture')
        if lock:lock.close()


if __name__ == '__main__':
    main()
