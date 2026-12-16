"""Lightweight local-ledger polling, independent of the selected calendar window."""
import hashlib
import json
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import select
from app import store, analytics_cache as cache


def settings():
    try:
        interval = int(os.getenv('ANALYTICS_SYNC_INTERVAL_SECONDS', '900'))
        lookback = int(os.getenv('ANALYTICS_SYNC_LOOKBACK_DAYS', '7'))
    except ValueError:
        interval, lookback = 900, 7
    return (0 if interval == 0 else max(300, interval), max(1, min(31, lookback)))


def register(workspace, shops):
    interval, _ = settings()
    if not interval:
        return
    with store.db(write=True) as conn:
        for shop in shops:
            identity = hashlib.sha256(json.dumps([workspace, shop['id']]).encode()).hexdigest()
            if not store.get(identity, 'analytics_poll', workspace, conn):
                store.put(conn, 'analytics_poll', {'id': identity, 'shop_id': shop['id'], 'next_at': time.time()+interval}, workspace)


def tick():
    """Enqueue bounded low-priority reads; active polls never overlap themselves."""
    from app import analytics_sources as sources
    from app import order_financial_summary
    order_financial_summary.tick()
    bootstrap()
    interval, lookback = settings()
    if not interval:
        return
    with store.db() as conn:
        configs = [(json.loads(payload), workspace) for payload, workspace in conn.execute(
            select(store.records.c.payload, store.records.c.shop).where(store.records.c.kind == 'analytics_poll'))]
    migrated = set()
    for config, workspace in configs:
        if config.get('enabled') is False or order_financial_summary.active(workspace, config['shop_id']):
            continue
        selected = sources.shops(workspace)
        if workspace not in migrated:
            cache.migrate_legacy(workspace, selected, sources.Window); migrated.add(workspace)
        if config['next_at'] > time.time():
            continue
        shop = next((s for s in selected if s['id'] == config['shop_id']), None)
        if not shop or not shop['timezone']:
            continue
        with store.db(write=True) as conn:
            current = store.get(config['id'], 'analytics_poll', workspace, conn)
            if not current or current['next_at'] > time.time():
                continue
            previous = store.get(current.get('job_id', ''), 'analytics_job', workspace, conn)
            if previous and previous['status'] in ('queued', 'running'):
                continue
            if previous and previous.get('finished_at', 0)+interval > time.time():
                current['next_at'] = previous['finished_at']+interval
                store.put(conn, 'analytics_poll', current, workspace); continue
            # A short scheduling lease also covers multiple worker processes.
            current['next_at'] = time.time()+interval
            store.put(conn, 'analytics_poll', current, workspace)
        today = datetime.now(ZoneInfo(shop['timezone'])).date()
        window = sources.Window(start_date=today-timedelta(days=lookback-1), end_date=today, shop_id=shop['id'])
        job = sources.enqueue(workspace, window, source_names=cache.LOCAL_SOURCES, include_previous=False, priority='background')
        with store.db(write=True) as conn:
            current = store.get(config['id'], 'analytics_poll', workspace, conn)
            current['job_id'] = job['id']; store.put(conn, 'analytics_poll', current, workspace)


def bootstrap():
    """Durable post-confirm handoff; retries reuse the existing job fingerprint."""
    from app import analytics_sources as sources
    # Reconcile grants confirmed before this handoff was installed, once per grant.
    with store.db(write=True) as conn:
        grants = conn.execute(select(store.records.c.payload, store.records.c.shop).where(
            store.records.c.kind == 'shop_grant')).all()
        for payload, workspace in grants:
            grant = json.loads(payload)
            if grant.get('confirmed_at') and not store.get(grant['id'], 'shop_sync_start', workspace, conn):
                store.put(conn, 'shop_sync_start', {'id':grant['id'], 'connection_id':grant['id'],
                    'status':'pending', 'created_at':time.time(), 'next_at':0}, workspace)
    with store.db() as conn:
        pending = [(json.loads(payload), workspace) for payload, workspace in conn.execute(
            select(store.records.c.payload, store.records.c.shop).where(store.records.c.kind == 'shop_sync_start'))]
    for event, workspace in pending:
        if event.get('status') not in ('pending','retry') or event.get('next_at',0)>time.time():continue
        grant=store.get(event['connection_id'],'shop_grant',workspace)
        if not grant or not grant.get('confirmed_at'):
            event['status']='cancelled'
        else:
            try:
                from app import shop_connections
                item, raw = shop_connections.cached(workspace,event['connection_id'])
                if not item or item.get('status')!='connected':
                    event['status']='cancelled'
                else:
                    ids={r['id'] for r in raw}
                    selected=[s for s in sources.shops(workspace) if s['id'] in ids]
                    register(workspace,selected)
                    jobs=[]
                    for shop in selected:
                        if not shop['timezone']:raise ValueError('店铺时区未知')
                        today=datetime.now(ZoneInfo(shop['timezone'])).date()
                        window=sources.Window(start_date=today-timedelta(days=settings()[1]-1),end_date=today,shop_id=shop['id'])
                        jobs.append(sources.enqueue(workspace,window,source_names=cache.LOCAL_SOURCES,
                            only_missing=True,include_previous=False,include_year_ago=False,priority='background')['id'])
                    event.update(status='queued',job_ids=jobs,queued_at=time.time(),error=None)
            except Exception:
                event.update(status='retry',next_at=time.time()+300,
                    error='授权已保存，订单财务同步排队失败，将稍后重试；请检查连接和店铺时区。')
        store.save(event,'shop_sync_start',workspace)
