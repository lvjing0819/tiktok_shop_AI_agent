"""Resumable full-history finance reads, without modifying order sync policy."""
import asyncio
import json
import time
from contextvars import ContextVar
from uuid import uuid4
from sqlalchemy import select
from app import store, analytics_sources as source, order_ledger as raw, finance_capture as finance
from app.failure_policy import exception_data

FLOOR = 1688169600  # Platform's documented finance history floor: 2023-07-01 UTC.
WINDOW = 31 * 86400
request_gate = ContextVar('finance_capture_request_gate', default=None)


async def call(*args, **kwargs):
    gate = request_gate.get()
    if gate is None:
        return await source.request(*args, **kwargs)
    async with gate:
        return await source.request(*args, **kwargs)


def error_info(exc):
    details = exception_data(exc)
    values={k:details[k] for k in ('code','http_status','error_origin','database_error_code','database_error_name','database_transaction_stage','database_rollback_confirmed') if k in details}
    business=getattr(exc,'code',None)
    if type(business) is int:values['upstream_code']=business
    if getattr(exc,'request_id',None):values['request_id']=exc.request_id
    return values


def jobs(workspace, kind, run_id):
    return [j for j in store.list_records(kind, workspace) if j.get('run_id') == run_id]


def page(data, field, state):
    rows = data.get(field)
    total = data.get('total_count')
    token = state.get('page_token', '')
    if rows is None and (total == 0 or token and not data.get('next_page_token') and total == state.get('page_count', 0)):
        rows = []
    if not isinstance(rows, list):
        raise raw.LedgerError('财务分页列表缺失')
    ids = [raw.identifier(r.get('id'), '财务分页 ID') for r in rows]
    if len(set(ids)) != len(ids) or set(ids).intersection(state.get('page_ids', [])):
        raise raw.LedgerError('财务分页身份重复，未跳过记录')
    if state.get('expected') is not None and state['expected'] != total:
        raise raw.LedgerError('分页期间总数变化，停止当前区间')
    following = data.get('next_page_token') or ''
    if following and (following == token or following in state.get('used_tokens', [])):
        raise raw.LedgerError('财务分页游标循环')
    count = state.get('page_count', 0) + len(rows)
    if not following and isinstance(total, int) and total != count:
        raise raw.LedgerError('财务分页数量不完整')
    return rows, {'page_token': following, 'page_count': count, 'expected': total,
        'page_ids': state.get('page_ids', []) + ids, 'used_tokens': state.get('used_tokens', []) + [token]}


async def discover(workspace, state, progress):
    shop = state['shop_id']
    while state['cursor'] < state['to_time']:
        lo, hi = state['cursor'], min(state['cursor'] + WINDOW, state['to_time'])
        response = await call(workspace, shop, '/finance/202309/statements',
            {'statement_time_ge': lo, 'statement_time_lt': hi, 'sort_field': 'statement_time',
             'sort_order': 'ASC', 'page_size': '100',
             **({'page_token': state['page_token']} if state.get('page_token') else {})})
        rows, checkpoint = page(response['data'], 'statements', state)
        with store.db(write=True) as conn:
            for statement in rows:
                stamp = statement.get('statement_time')
                if not isinstance(stamp, (int, float)) or not lo <= stamp < hi:
                    raise raw.LedgerError('结算单时间越界或缺失')
                sid = statement['id']
                finance.store_raw(conn, workspace, shop, 'statement', sid, statement, statement_id=sid)
                jid = source.key(state['run_id'], 'statement', sid)
                if not store.get(jid, 'finance_statement_job', workspace, conn):
                    store.put(conn, 'finance_statement_job', {'id': jid, 'run_id': state['run_id'],
                        'shop_id': shop, 'statement_id': sid, 'raw_only': state.get('raw_only', False), 'status': 'queued', 'page_count': 0,
                        'page_token': '', 'page_ids': [], 'currency': statement.get('currency')}, workspace)
            next_state = {**state, 'statements_seen': state['statements_seen'] + len(rows)}
            if checkpoint['page_token']:
                next_state.update(checkpoint)
            else:
                next_state.update(cursor=hi, page_token='', page_count=0, page_ids=[], expected=None, used_tokens=[])
            store.put(conn, 'finance_capture', next_state, workspace)
        state.update(next_state)
        progress(state)
    state.update(phase='flows')
    store.save(state, 'finance_capture', workspace)


async def flow_job(workspace, job):
    shop, sid = job['shop_id'], job['statement_id']
    reviewed = job.get('reviewed', False)
    try:
        while True:
            response = await call(workspace, shop, f'/finance/202501/statements/{sid}/statement_transactions',
                {'page_size': '100', 'sort_field': 'order_create_time', 'sort_order': 'ASC',
                 **({'page_token': job['page_token']} if job.get('page_token') else {})})
            data = response['data']
            if data.get('id') != sid:
                raise raw.LedgerError('返回结算单 ID 不匹配')
            rows, checkpoint = page(data, 'transactions', job)
            with store.db(write=True) as conn:
                for transaction in rows:
                    result = finance.store_flow(conn, workspace, shop, sid, transaction, data)
                    reviewed = reviewed or result == 'review'
                    # Only IDs in this live response seed order queries. No legacy
                    # order table, cache or prior-run finance record is consulted.
                    for field in ('order_id', 'adjustment_order_id', 'associated_order_id'):
                        oid = transaction.get(field)
                        if oid:
                            raw.identifier(oid, '财务流水关联订单 ID')
                            jid = source.key(job['run_id'], 'order', oid)
                            if not store.get(jid, 'finance_order_job', workspace, conn):
                                store.put(conn, 'finance_order_job', {'id': jid, 'run_id': job['run_id'],
                                    'shop_id': shop, 'order_id': oid, 'raw_only': job.get('raw_only', False), 'status': 'queued'}, workspace)
                next_job = dict(job)
                next_job.update(checkpoint, reviewed=reviewed, status='running' if checkpoint['page_token'] else ('review' if reviewed else 'completed'),
                    request_id=response.get('request_id'), error=None, error_info=None, error_detail=None)
                store.put(conn, 'finance_statement_job', next_job, workspace)
            job.update(next_job)
            if not checkpoint['page_token']:
                return
    except Exception as exc:
        job.update(status='retry', error=type(exc).__name__, error_info=error_info(exc), error_detail=str(exc) if isinstance(exc, raw.LedgerError) else None)
        store.save(job, 'finance_statement_job', workspace)


def prepare_orders(workspace, state):
    with store.db(write=True) as conn:
        state.update(phase='order_discovery')
        store.put(conn, 'finance_capture', state, workspace)


async def discover_orders(workspace, state, progress):
    """Independent order ID coverage; never depends on a paused order writer."""
    shop = state['shop_id']
    if state.get('order_cursor') is None:
        first = await call(workspace, shop, '/order/202309/orders/search',
            {'page_size': '1', 'sort_field': 'create_time', 'sort_order': 'ASC'}, {})
        data = first['data']; rows = data.get('orders')
        if rows is None and data.get('total_count') == 0:
            rows = []
        if not isinstance(rows, list):
            raise raw.LedgerError('财务同步无法核对最早订单')
        state['order_cursor'] = rows[0]['create_time'] if rows else state['to_time']
        state['order_paging'] = {}
        store.save(state, 'finance_capture', workspace)
    while state['order_cursor'] < state['to_time']:
        lo, hi = state['order_cursor'], min(state['order_cursor'] + 7 * 86400, state['to_time'])
        checkpoint = state.get('order_paging', {})
        response = await call(workspace, shop, '/order/202309/orders/search',
            {'page_size': '100', 'sort_field': 'create_time', 'sort_order': 'ASC',
             **({'page_token': checkpoint['page_token']} if checkpoint.get('page_token') else {})},
            {'create_time_ge': lo, 'create_time_lt': hi})
        rows, following = page(response['data'], 'orders', checkpoint)
        with store.db(write=True) as conn:
            for row in rows:
                if not lo <= row.get('create_time', -1) < hi:
                    raise raw.LedgerError('财务订单检索创建时间越界')
                oid = row['id']; jid = source.key(state['run_id'], 'order', oid)
                if not store.get(jid, 'finance_order_job', workspace, conn):
                    store.put(conn, 'finance_order_job', {'id': jid, 'run_id': state['run_id'],
                        'shop_id': shop, 'order_id': oid, 'raw_only': state.get('raw_only', False), 'status': 'queued'}, workspace)
            next_state = dict(state)
            if following['page_token']:
                next_state['order_paging'] = following
            else:
                next_state.update(order_cursor=hi, order_paging={})
            store.put(conn, 'finance_capture', next_state, workspace)
        state.update(next_state)
        progress(state)
    state.update(phase='orders', orders_discovered=True,
        order_count=len(jobs(workspace, 'finance_order_job', state['run_id'])))
    store.save(state, 'finance_capture', workspace)


async def order_job(workspace, job):
    try:
        response = await call(workspace, job['shop_id'],
            f"/finance/202501/orders/{job['order_id']}/statement_transactions", {})
        data = response['data']
        with store.db(write=True) as conn:
            result = finance.store_order_financial(conn, workspace, job['shop_id'], job['order_id'], data,
                summarize=not job.get('raw_only', False))
            job.update(status=result if result in ('review', 'deferred') else 'completed', request_id=response.get('request_id'), error=None, error_info=None, error_detail=None)
            store.put(conn, 'finance_order_job', job, workspace)
    except Exception as exc:
        job.update(status='retry', error=type(exc).__name__, error_info=error_info(exc), error_detail=str(exc) if isinstance(exc, raw.LedgerError) else None)
        store.save(job, 'finance_order_job', workspace)


async def run_jobs(workspace, state, kind, function, progress, concurrency):
    pending = [j for j in jobs(workspace, kind, state['run_id']) if j['status'] in ('queued', 'retry', 'running')]
    remaining = iter(pending)
    processed = 0
    async def worker():
        nonlocal processed
        for job in remaining:
            await function(workspace, job)
            processed += 1
            state['processed_in_phase'] = processed
            progress(state)
    # One slow request must not hold up the other three worker slots. This is
    # local iteration over durable jobs; the shared request gate still caps all
    # shops together and each job commits its own checkpoint independently.
    workers = [asyncio.create_task(worker()) for _ in range(concurrency)]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    rows = jobs(workspace, kind, state['run_id'])
    state[kind + '_counts'] = {s: sum(r['status'] == s for r in rows) for s in ('queued', 'running', 'retry', 'completed', 'review', 'deferred')}
    store.save(state, 'finance_capture', workspace)
    return not any(j['status'] in ('queued', 'retry', 'running') for j in rows)


def requeue_approved_refunds(workspace, state):
    """Only explicitly approved, matching evidence may reopen review jobs."""
    candidates = [d for d in store.list_records('financial_decision', workspace)
        if d.get('shop_id') == state['shop_id'] and d.get('code') in ('NO_REVENUE_BASE_RECORD', 'ORDER_FINANCIAL_COUNT_MISMATCH', 'NEGATIVE_REVENUE_RECORD', 'SAME_STATEMENT_ADJUSTMENT', 'ADJUSTMENT_HAS_REVENUE_OR_SHIPPING')
        and d.get('status') == 'pending']
    count = 0
    with store.db(write=True) as conn:
        for event in candidates:
            evidence = raw.unseal(event['sealed_evidence'])
            if event['code'] == 'NO_REVENUE_BASE_RECORD':
                eligible = (finance.approved_zero_base(evidence.get('rows', []))
                    or finance.approved_shipping_pair(evidence.get('rows', [])))
            elif event['code'] == 'NEGATIVE_REVENUE_RECORD':
                eligible = (finance.explicit_refund_adjustment(evidence.get('rows', []))
                    or finance.approved_mixed_adjustments(evidence.get('rows', [])))
            elif event['code'] == 'ADJUSTMENT_HAS_REVENUE_OR_SHIPPING':
                eligible = finance.approved_shipping_pair(evidence.get('rows', []))
            elif event['code'] == 'SAME_STATEMENT_ADJUSTMENT':
                eligible = finance.approved_affiliate_pair(evidence.get('rows', []))
            else:
                eligible = finance.no_statement_data(evidence)
            if not eligible:
                continue
            oid = event['business_key']['order_id']
            job = store.get(source.key(state['run_id'], 'order', oid), 'finance_order_job', workspace, conn)
            if job and job['status'] == 'review':
                job.update(status='queued', approved_policy=finance.POLICY)
                store.put(conn, 'finance_order_job', job, workspace)
                event.update(status='approved_pending_recheck', approved_policy=finance.POLICY)
                store.put(conn, 'financial_decision', event, workspace)
                count += 1
        if count:
            state.update(status='running', phase='orders')
            store.put(conn, 'finance_capture', state, workspace)
    return count


def requeue_prior_empty_snapshots(workspace, state):
    if state.get('deferred_policy_applied') == 'no_statement_id_v1':
        return
    count = 0
    with store.db(write=True) as conn:
        rows = conn.execute(select(finance.records).where(finance.records.c.workspace == workspace,
            finance.records.c.shop_id == state['shop_id'], finance.records.c.source == 'order_financial')).mappings().all()
        for record in rows:
            if not finance.no_statement_data(raw.unseal(record['sealed'])['record']):
                continue
            jid = source.key(state['run_id'], 'order', record['source_id'])
            job = store.get(jid, 'finance_order_job', workspace, conn)
            if job and job['status'] in ('completed', 'review'):
                job.update(status='queued', approved_policy=finance.POLICY)
                store.put(conn, 'finance_order_job', job, workspace)
                count += 1
        next_state = {**state, 'deferred_policy_applied': 'no_statement_id_v1'}
        if count:
            next_state.update(status='running', phase='orders')
        store.put(conn, 'finance_capture', next_state, workspace)
    state.update(next_state)


async def sync_shop(workspace, shop_id, *, progress=lambda state: None, concurrency=4, refresh=False, raw_only=False):
    raise raw.LedgerError('旧混合财务同步已停用；当前仅允许rebuild_raw_finance.py导入逐笔流水，SKU汇总保持不动')


async def _retired_mixed_sync_shop(workspace, shop_id, *, progress=lambda state: None, concurrency=4, refresh=False, raw_only=False):
    from app.order_financial_summary import acknowledge as acknowledge_summary
    acknowledge_summary(workspace, shop_id, 'finance')
    identity = source.key('finance_capture_v1', workspace, shop_id)
    state = store.get(identity, 'finance_capture', workspace)
    if state and refresh:
        store.save({**state, 'id': state['run_id'], 'archived_at': time.time(),
            'archive_reason': '显式启动新一轮全量API读取'}, 'finance_capture_history', workspace)
        state = None
    if state and bool(state.get('raw_only', False)) != raw_only:
        raise raw.LedgerError('财务同步模式不同；恢复须沿用原模式，显式新一轮使用--refresh')
    if state and state.get('discovery_policy') != 'live_api_only_v1':
        store.save({**state, 'id': state['run_id'], 'status': 'superseded',
            'superseded_reason': '用户要求完全从实时API重新发现，不沿用旧表订单清单'}, 'finance_capture_history', workspace)
        state = None
    if state:
        requeue_approved_refunds(workspace, state)
        requeue_prior_empty_snapshots(workspace, state)
    if state and state['status'] in ('completed', 'completed_with_reviews') and state.get('orders_discovered'):
        return state
    if not state:
        state = {'id': identity, 'run_id': str(uuid4()), 'shop_id': shop_id, 'status': 'running', 'phase': 'discover',
            'cursor': FLOOR, 'to_time': int(time.time()), 'statements_seen': 0, 'page_token': '', 'page_count': 0,
            'page_ids': [], 'started_at': time.time(), 'discovery_policy': 'live_api_only_v1', 'raw_only': raw_only}
    state.update(status='running', error=None, error_info=None, error_detail=None)
    if state['phase'] in ('orders', 'done') and not state.get('orders_discovered'):
        state['phase'] = 'order_discovery'
    store.save(state, 'finance_capture', workspace)
    try:
        if state['phase'] == 'discover':
            await discover(workspace, state, progress)
        if state['phase'] == 'flows':
            if not await run_jobs(workspace, state, 'finance_statement_job', flow_job, progress, concurrency):
                state.update(status='retry'); store.save(state, 'finance_capture', workspace); return state
            prepare_orders(workspace, state)
        if state['phase'] == 'order_discovery':
            await discover_orders(workspace, state, progress)
        if state['phase'] == 'orders':
            if not await run_jobs(workspace, state, 'finance_order_job', order_job, progress, concurrency):
                state.update(status='retry'); store.save(state, 'finance_capture', workspace); return state
        reviews = [d for d in store.list_records('financial_decision', workspace) if d['shop_id'] == shop_id and d['status'] == 'pending']
        state.update(status='completed_with_reviews' if reviews else 'completed', decision_count=len(reviews),
            finished_at=time.time(), phase='done')
    except Exception as exc:
        state.update(status='retry', error=type(exc).__name__, error_info=error_info(exc), error_detail=str(exc) if isinstance(exc, raw.LedgerError) else None)
    store.save(state, 'finance_capture', workspace)
    progress(state)
    if state.get('status') in ('completed', 'completed_with_reviews'):
        from app.order_financial_summary import queue_shop
        with store.db(write=True) as conn: queue_shop(conn, workspace, shop_id)
    return state
