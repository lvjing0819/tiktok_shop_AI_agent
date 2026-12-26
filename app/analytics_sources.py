"""Audited, read-only dashboard sources and durable refresh jobs.

Snapshots are keyed by workspace, shop, source and exact requested window.
An empty page, missing field, partial page and failed request remain distinct.
"""
import asyncio
import hashlib
import json
import re
import time
from calendar import monthrange
from datetime import date, datetime, time as midnight, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from app import store, shop_api as api, shop_read, analytics_cache as cache

SOURCES = ('orders', 'finance', 'affiliate', 'performance', 'videos')
CURRENCIES = {'MY': 'MYR', 'TH': 'THB', 'SG': 'SGD', 'ID': 'IDR', 'VN': 'VND', 'PH': 'PHP', 'US': 'USD', 'GB': 'GBP', 'JP': 'JPY', 'MX': 'MXN', 'KR': 'KRW', 'SA': 'SAR', 'AU': 'AUD', 'CA': 'CAD', 'TR': 'TRY', **dict.fromkeys(('AT','BE','CY','EE','FI','FR','DE','GR','HR','IE','IT','LT','LU','LV','MT','NL','PT','SI','SK','ES'), 'EUR')}


class Window(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_date: date
    end_date: date
    site: str = Field(default='ALL', pattern=r'^(ALL|[A-Z]{2})$')
    shop_id: str = Field(default='ALL', pattern=r'^(ALL|[0-9]{1,40})$')

    @model_validator(mode='after')
    def dates(self):
        if not 0 <= (self.end_date - self.start_date).days < 31:
            raise ValueError('单次请选择1至31天，系统自动对比前一个等长周期')
        if self.start_date < date(2023, 7, 1) or self.end_date > datetime.now(timezone.utc).date() + timedelta(days=1):
            raise ValueError('日期须在2023-07-01至今天之间')
        return self

    def previous(self):
        days = (self.end_date - self.start_date).days + 1
        return self.model_copy(update={'start_date': self.start_date - timedelta(days=days), 'end_date': self.start_date - timedelta(days=1)})

    def year_ago(self):
        def shift(value):
            return value.replace(year=value.year-1, day=min(value.day, monthrange(value.year-1, value.month)[1]))
        return self.model_copy(update={'start_date': shift(self.start_date), 'end_date': shift(self.end_date)})


def comparison_periods(window, include_previous=True, include_year_ago=True):
    periods = [('current', window)]
    if include_previous:periods.append(('previous', window.previous()))
    year = window.year_ago()
    if (include_year_ago and year.start_date >= date(2023, 7, 1)
            and (year.end_date-year.start_date).days == (window.end_date-window.start_date).days):
        periods.append(('year_ago', year))
    return periods


def key(*values):
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()


def shops(workspace):
    from app import shop_connections
    rows = {}
    for country in shop_connections.listing(workspace)['countries']:
        for shop in country['shops']:
            rows.setdefault(shop['id'], {**shop_read.public_shop(shop),
                'timezone': shop_read.MARKET_ZONES.get(shop.get('region')),
                'currency': CURRENCIES.get(shop.get('region'))})
    return list(rows.values())


def selected_shops(workspace, window):
    return [s for s in shops(workspace) if (window.site == 'ALL' or s['region'] == window.site) and (window.shop_id == 'ALL' or s['id'] == window.shop_id)]


def period_sources(workspace, shop, window, *, coverage_only=False):
    from app import order_financial_summary as model
    snaps = {}
    if shop['timezone'] and model.active(workspace, shop['id']):
        snaps = model.period_snapshots(workspace, shop['id'], window, shop['timezone'],
                                       coverage_only=coverage_only)
    for source in SOURCES:
        if source not in snaps:
            snaps[source] = snapshot(workspace, shop['id'], source, window, shop['timezone'])
    return snaps


def snapshot(workspace, shop_id, source, window, shop_zone=None):
    from app import affiliate_orders
    if source=='affiliate' and affiliate_orders.active(workspace,shop_id):
        shop_zone=shop_zone or next((s['timezone'] for s in shops(workspace) if s['id']==shop_id),None)
        if not shop_zone:raise affiliate_orders.CaptureError('店铺时区缺失，不能回退旧联盟快照')
        return affiliate_orders.snapshot(workspace,shop_id,window,shop_zone)
    from app import order_financial_summary as read_model
    if source in ('orders', 'finance') and read_model.active(workspace, shop_id):
        shop_zone = shop_zone or next((s['timezone'] for s in shops(workspace) if s['id'] == shop_id), None)
        if not shop_zone: return None
        # Activated shops never silently fall back to a legacy source.
        return read_model.snapshot(workspace, shop_id, source, window, shop_zone)
    from app.order_ledger import dashboard_snapshot
    published=dashboard_snapshot(workspace,shop_id,source,window,shop_zone) if source in cache.LOCAL_SOURCES else None
    if published is not None:return published

    if source in ('performance','videos'):
        row = store.get(key(workspace, shop_id, source, window.start_date, window.end_date), 'analytics_source', workspace)
        return row if row and row.get('data',{}).get('date_basis') == 'order_created_date_local_v2' else None

    if source in cache.LOCAL_SOURCES:
        shop_zone = shop_zone or next((s['timezone'] for s in shops(workspace) if s['id'] == shop_id), None)
        if shop_zone:
            local = cache.lookup(workspace, shop_id, source, window, shop_zone)
            if local:
                return local
    row = store.get(key(workspace, shop_id, source, window.start_date, window.end_date), 'analytics_source', workspace)
    if source == 'finance' and row and row.get('data',{}).get('date_basis') != 'order_created_date_local_v2':return None
    return row


def bounds(window, zone):
    tz = ZoneInfo(zone)
    return {'create_time_ge': int(datetime.combine(window.start_date, midnight.min, tz).timestamp()),
            'create_time_lt': int(datetime.combine(window.end_date + timedelta(days=1), midnight.min, tz).timestamp())}


async def request(workspace, shop_id, path, query, body=None):
    from app.shop_connections import connection_for_shop, selected
    identifier = connection_for_shop(workspace, shop_id)
    with selected(workspace, identifier):
        return await _request_selected(workspace, shop_id, path, query, body)


async def _request_selected(workspace, shop_id, path, query, body=None):
    # Keep endpoint selection internal; never accept paths from callers/models.
    if not (path in ('/order/202309/orders/search', '/order/202507/orders', '/finance/202309/statements', '/affiliate_seller/202410/orders/search', '/analytics/202609/shop/performance', '/analytics/202605/shop_videos/performance')
            or re.fullmatch(r'/finance/202501/(?:statements|orders)/[0-9]{1,40}/statement_transactions', path)):
        raise ValueError('未开放此数据源')
    cfg = api.config()
    encoded = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode() if body is not None else b''
    refresh_token = False
    refreshed = False
    for attempt in range(3):
        tokens, generation = await api.access(workspace, cfg, force=refresh_token)
        refresh_token = False
        current = api.connection(workspace)
        if not current or current['generation'] != generation or not current.get('sealed'):
            raise api.ShopError('连接发生变化，请重新同步')
        shop = next((s for s in api.unseal(current['sealed'], cfg).get('shops', []) if s['id'] == shop_id), None)
        if not shop:
            raise api.ShopError('店铺已不在授权列表')
        params = {'app_key': cfg['app_key'], 'timestamp': str(int(time.time())), 'shop_cipher': shop['cipher'], **query}
        params['sign'] = api.sign(path, params, encoded, cfg['app_secret'])
        try:
            result = await api.request_json(api.API_ROOT + path, method='POST' if body is not None else 'GET', params=params, content=encoded or None,
                                            headers={'x-tts-access-token': tokens['access_token'], 'Content-Type': 'application/json'})
        except api.ShopAPIError as exc:
            if exc.code == 105002 and not refreshed and attempt < 2:
                refresh_token = refreshed = True
                continue
            raise
        except api.ShopError as exc:
            from app.failure_policy import exception_data, TRANSIENT
            message = str(exc)
            transient = (exception_data(exc).get('code') in TRANSIENT
                or message == 'TikTok Shop 网络或返回格式异常，请稍后重试'
                or bool(re.search(r'HTTP (429|500|502|503|504)\b', message)))
            if transient and attempt < 2:
                await asyncio.sleep((5 if '429' in message else 2) * (attempt + 1))
                continue
            raise
        with store.db() as conn:
            api.locked(conn, workspace, generation, cfg)
        await asyncio.sleep(0.6)
        return result


def clean_details(order):
    cleaned = shop_read.clean_order(order)
    # Only province/state is retained. Never persist a name, street, phone or postal code.
    districts = (order.get('recipient_address') or {}).get('district_info') or []
    province = next((d.get('address_name') for d in districts if d.get('address_level') == 'L1'), None)
    cleaned['region'] = province if isinstance(province, str) and len(province) <= 150 else None
    for field in ('delivery_time', 'cancel_time', 'cancel_reason', 'cancellation_initiator'):
        if field in order:
            cleaned[field] = order[field]
    for target, original in zip(cleaned['line_items'], order.get('line_items', [])):
        # v202507 sub_item_info lists each physical unit once; no guessed quantities.
        sub = original.get('sub_item_info')
        target['unit_count'] = len(sub) if isinstance(sub, list) and sub else 1
        target['cancel_reason'] = original.get('cancel_reason')
    return cleaned


async def fetch_source(workspace, shop, source, window, heartbeat=lambda: None, progress=None, resume=None):
    from app import affiliate_orders
    if source=='affiliate' and affiliate_orders.active(workspace,shop['id']):
        return {**affiliate_orders.snapshot(workspace,shop['id'],window,shop['timezone']),
            'id':key(workspace,shop['id'],source,window.start_date,window.end_date)}
    from app import order_financial_summary as read_model
    if source in ('orders', 'finance'):
        if read_model.active(workspace, shop['id']):
            result = read_model.snapshot(workspace, shop['id'], source, window, shop['timezone'])
            result.update(id=key(workspace, shop['id'], source, window.start_date, window.end_date), read_model=True)
            return result
    refs = []
    affiliate_pages = []
    async def call(path, query, body=None):
        heartbeat()
        value = await request(workspace, shop['id'], path, query, body)
        refs.append({'path': path, 'request_id': value.get('request_id'), 'retrieved_at': time.time()})
        if source == 'affiliate':affiliate_pages.append({'response':value,'retrieved_at':time.time()})
        return value['data']
    async def pages(path, field, query, body=None, limit=20):
        token = ''; seen_tokens = set(); rows = []; seen = set(); total = None; consistent = True
        for _ in range(limit):
            data = await call(path, {**query, **({'page_token': token} if token else {})}, body)
            page = data.get(field)
            if page is None and data.get('total_count') == 0:
                page = []
            # TikTok may issue an extra cursor at an exact page-size multiple,
            # then omit the list on the terminal page while retaining the total.
            # Accept it only when the already collected count proves completeness.
            collected = sum(len(r.get('skus', [])) for r in rows) if source == 'affiliate' else len(rows)
            if (page is None and token and not data.get('next_page_token')
                    and isinstance(data.get('total_count'), int)
                    and data['total_count'] == collected and total == collected):
                page = []
            if not isinstance(page, list):
                raise api.ShopError('数据源未返回有效列表，不能视为空结果')
            for row in page:
                identity = str(row.get('id'))
                # Affiliate API counts SKU orders, and the same order can span pages.
                if source == 'affiliate':
                    rows.append(row)
                elif identity not in seen:
                    seen.add(identity); rows.append(row)
                else:consistent = False
            count = data.get('total_count')
            if total is not None and count is not None and total != count:consistent = False
            if count is not None:total = count
            token = data.get('next_page_token') or ''
            if not token:
                expected = sum(len(r.get('skus', [])) for r in rows) if source == 'affiliate' else len(rows)
                return rows, consistent and (total is None or expected == total)
            if token in seen_tokens:
                return rows, False
            seen_tokens.add(token)
        return rows, False
    time_filter = bounds(window, shop['timezone'])
    date_filter = {'start_date_ge': window.start_date.isoformat(), 'end_date_lt': (window.end_date + timedelta(days=1)).isoformat(), 'currency': 'LOCAL'}
    complete = True
    continuation = None
    def checkpoint(data, **counts):
        if progress:
            progress({'id': key(workspace, shop['id'], source, window.start_date, window.end_date),
                      'source': source, 'shop_id': shop['id'], 'start_date': str(window.start_date), 'end_date': str(window.end_date),
                      'complete': False, 'retrieved_at': time.time(), 'evidence': refs[-3:], 'data': data, 'finance_resume':continuation}, counts)
    if source == 'orders':
        rows, complete = await pages('/order/202309/orders/search', 'orders', {'page_size': '100', 'sort_field': 'create_time', 'sort_order': 'ASC'}, time_filter)
        details = {}
        for offset in range(0, len(rows), 50):
            d = await call('/order/202507/orders', {'ids': ','.join(r['id'] for r in rows[offset:offset+50])})
            for r in d.get('orders', []):
                details[r['id']] = clean_details(r)
            checkpoint({'rows': [details[r['id']] for r in rows[offset:offset+50] if r['id'] in details]}, rows_read=len(details), rows_total=len(rows))
        result = {'rows': [details.get(r['id'], shop_read.clean_order(r)) for r in rows], 'details_complete': len(details) == len(rows)}
        complete = complete and result['details_complete']
    elif source == 'finance':
        # Build the order cohort first. Settlement can happen outside this window.
        if resume:
            orders=resume['orders']; complete=resume['order_list_complete']
        else:
            orders, complete = await pages('/order/202309/orders/search','orders',
                {'page_size':'100','sort_field':'create_time','sort_order':'ASC'},time_filter)
            orders=[{k:r.get(k) for k in ('id','create_time')} for r in orders]
        tx=list((resume or {}).get('rows',[])); cohort_orders=list((resume or {}).get('cohort_orders',[]))
        checked=[r['id'] for r in cohort_orders]; pending=[r['id'] for r in cohort_orders if not r.get('has_transactions')]
        statement_ids={r['statement_id'] for r in tx if r.get('statement_id')}
        start=(resume or {}).get('index',0)
        stop=min(start+20,len(orders)) if progress is not None else len(orders)
        for order_index in range(start,stop):
            order=orders[order_index]
            created=order.get('create_time')
            if not isinstance(created,(int,float)) or not time_filter['create_time_ge'] <= created < time_filter['create_time_lt']:
                complete=False
                continue
            data=await call(f"/finance/202501/orders/{order['id']}/statement_transactions",{})
            if str(data.get('order_id','')) != order['id']:
                raise api.ShopError('财务接口返回订单与本次查询不一致')
            entries=data.get('sku_transactions')
            if not isinstance(entries,list):
                raise api.ShopError('订单结算流水格式异常，不能视为零结算')
            checked.append(order['id'])
            cohort_orders.append({'id':order['id'],'create_time':created,'has_transactions':bool(entries)})
            if not entries:pending.append(order['id'])
            for index,row in enumerate(entries):
                if not isinstance(row,dict):raise api.ShopError('订单结算流水格式异常')
                statement_id=str(row.get('statement_id') or '')
                if statement_id:statement_ids.add(statement_id)
                tx.append({**row,'id':str(row.get('id') or row.get('transaction_id') or f"{order['id']}:{index}"),
                    'type':'ORDER','order_id':order['id'],'order_create_time':created,
                    'currency':data.get('currency'),'statement_id':statement_id})
            continuation={'orders':orders,'order_list_complete':complete,'index':order_index+1,
                'rows':tx,'cohort_orders':cohort_orders}
            checkpoint({'statements':[],'rows':tx,'date_basis':'order_created_date_local_v2',
                'cohort_orders':cohort_orders,'cohort_order_count':len(orders),'checked_order_count':len(checked),
                'unsettled_order_count':len(pending),'statement_ids':sorted(statement_ids)},
                orders_read=len(checked),orders_total=len(orders))
        result={'statements':[],'rows':tx,'date_basis':'order_created_date_local_v2',
            'cohort_orders':cohort_orders,'cohort_order_count':len(orders),'checked_order_count':len(checked),
            'unsettled_order_count':len(pending),'statement_ids':sorted(statement_ids)}
        if stop < len(orders):complete=False
        else:continuation=None
    elif source == 'affiliate':
        rows, complete = await pages('/affiliate_seller/202410/orders/search', 'orders', {'page_size': '100'}, time_filter)
        # An order can span pages. Preserve all native attribution rows: the API
        # exposes no stable attribution-line ID. Canonical ingestion validates
        # exact duplicates before the worker publishes a dashboard snapshot.
        grouped = {}
        for r in rows:
            g = grouped.setdefault(r['id'], {**r, 'skus': []})
            g['skus'].extend(r.get('skus', []))
        result = {'rows': list(grouped.values())}
    elif source == 'performance':
        complete=False
        result={'date_basis':'order_created_date_local_v2','unavailable_reason':'平台区间GMV不是订单创建期指标，暂不混入本页','performance':{}}
    elif source == 'videos':
        complete=False
        result={'date_basis':'order_created_date_local_v2','unavailable_reason':'平台视频区间指标不能归属订单创建期','rows':[]}

    return {'id': key(workspace, shop['id'], source, window.start_date, window.end_date), 'shop_id': shop['id'], 'source': source,
            'start_date': str(window.start_date), 'end_date': str(window.end_date), 'complete': complete, 'retrieved_at': time.time(),
            'schema_version': 1, 'evidence': refs, 'data': result, 'finance_resume':continuation,
            **({'_affiliate_pages':affiliate_pages} if source=='affiliate' else {})}


def enqueue(workspace, window, *, only_missing=False, source_names=SOURCES, include_previous=True, include_year_ago=None, priority='interactive', history_sync=False):
    selected = selected_shops(workspace, window)
    if not selected:
        raise ValueError('没有符合筛选条件的已授权店铺')
    if any(not s['timezone'] for s in selected):
        raise ValueError('该店铺需要先配置明确时区')
    units = []
    for s in selected:
        for period, w in comparison_periods(window, include_previous, include_previous if include_year_ago is None else include_year_ago):
            for source in source_names:
                from app.order_financial_summary import active as summary_active
                if source in cache.LOCAL_SOURCES and summary_active(workspace, s['id']):
                    continue
                from app.affiliate_orders import active as affiliate_active
                if source=='affiliate' and affiliate_active(workspace,s['id']):continue
                attempt=store.get(key(workspace,s['id'],source,w.start_date,w.end_date),'analytics_attempt',workspace) if only_missing and period=='year_ago' and source in ('performance','videos') else None
                if attempt and attempt.get('platform_code')==28001022 and time.time()-attempt.get('attempted_at',0)<86400:
                    continue
                existing = snapshot(workspace, s['id'], source, w, s['timezone']) if only_missing else None
                if only_missing and existing and not existing.get('missing_dates') and not (source=='finance' and not existing.get('complete')):
                    continue
                spans = cache.missing_ranges(workspace, s['id'], source, w, s['timezone']) if only_missing and source in cache.LOCAL_SOURCES else [(w.start_date, w.end_date)]
                if source=='finance' and existing and not existing.get('complete'):
                    spans=[(w.start_date,w.end_date)]
                for start, end in spans:
                    units.append({'shop_id': s['id'], 'source': source, 'start_date': str(start), 'end_date': str(end), 'period': period})
    fingerprint = key(workspace, window.model_dump(mode='json'), only_missing, list(source_names), include_previous, include_year_ago, priority, history_sync)
    with store.db(write=True) as conn:
        rows = conn.execute(select(store.records.c.payload).where(store.records.c.kind == 'analytics_job', store.records.c.shop == workspace).with_for_update()).all()
        for row in rows:
            job = json.loads(row[0])
            if job.get('fingerprint') == fingerprint and job['status'] in ('queued', 'running'):
                return public_job(job)
        job = {'id': str(uuid4()), 'fingerprint': fingerprint, 'window': window.model_dump(mode='json'), 'shop_ids': [s['id'] for s in selected], 'status': ('history_queued' if history_sync else 'queued') if units else 'completed', 'history_sync':history_sync, 'created_at': time.time(), 'requested_at': time.time(), 'priority': priority, 'only_missing': only_missing, 'lease_until': 0, 'completed': [], 'errors': [], 'partial_sources': [], 'units': units, 'total': len(units)}
        # Recover only unfinished finance cursors from the same workspace/unit.
        if only_missing:
            wanted={identity(u) for u in units if u['source']=='finance'}
            previous=sorted(store.list_records('analytics_job',workspace),key=lambda r:r.get('created_at',0),reverse=True)
            for older in previous:
                for unit_id,cursor in older.get('source_cursors',{}).items():
                    if unit_id in wanted and unit_id not in job.setdefault('source_cursors',{}):
                        job['source_cursors'][unit_id]=cursor
        store.put(conn, 'analytics_job', job, workspace)
    return public_job(job)


def public_job(job):
    result={k: job.get(k) for k in ('id', 'status', 'created_at', 'finished_at', 'progress', 'completed', 'errors', 'total', 'window', 'active_source', 'partial_sources', 'data_version')}
    if result['status']=='history_queued':result['status']='queued'
    return result


def identity(unit):
    return f"{unit['shop_id']}:{unit['source']}:{unit['start_date']}:{unit['end_date']}"


def job_units(job):
    if 'units' in job:
        return job['units']
    # Resume pre-migration jobs without losing their completed sources.
    window = Window(**job['window'])
    return [{'shop_id': shop, 'source': source, 'start_date': str(w.start_date), 'end_date': str(w.end_date), 'period': label}
            for label, w in (('current', window), ('previous', window.previous())) for shop in job['shop_ids'] for source in SOURCES
            if 'requested_sources' not in job or f"{shop}:{source}:{w.start_date}:{w.end_date}" in job['requested_sources']]


def process_one(job_ids=None):
    """Run one source then yield; newly viewed ranges take priority at boundaries."""
    claimed = None; now = time.time()
    with store.db(write=True) as conn:
        rows = conn.execute(select(store.records.c.payload, store.records.c.shop).where(store.records.c.kind == 'analytics_job').with_for_update(skip_locked=True)).all()
        available = [(json.loads(payload), workspace) for payload, workspace in rows
                     if json.loads(payload)['status'] in ('queued', 'running', 'history_queued') and json.loads(payload).get('lease_until', 0) < now
                     and (job_ids is None or json.loads(payload)['id'] in job_ids)]
        available.sort(key=lambda pair: (pair[0].get('priority') != 'background', pair[0].get('requested_at', pair[0]['created_at'])), reverse=True)
        if available:
            job, workspace = available[0]
            job.update(status='running', lease_until=now+120, lease_token=str(uuid4()))
            store.put(conn, 'analytics_job', job, workspace); claimed = workspace, job
    if not claimed:
        return False
    workspace, job = claimed
    def save(conn=None):
        if conn is None:
            with store.db(write=True) as opened:
                return save(opened)
        current = store.get(job['id'], 'analytics_job', workspace, conn)
        if not current or current.get('lease_token') != job['lease_token']:
            raise ValueError('同步租约已变化')
        job['requested_at'] = max(current.get('requested_at', 0), job.get('requested_at', 0))
        store.put(conn, 'analytics_job', job, workspace)
    def heartbeat():
        job['lease_until'] = time.time()+120
        save()
    completed = set(job['completed']) | {identity(e) for e in job['errors']}
    pending = [u for u in job_units(job) if identity(u) not in completed]
    order = {'orders': 0, 'performance': 1, 'affiliate': 2, 'finance': 3, 'videos': 4}
    pending.sort(key=lambda u: ({'current': 0, 'previous': 1, 'year_ago': 2}.get(u.get('period'), 0), order[u['source']], u['start_date']))
    if pending:
        unit = pending[0]; source = unit['source']
        window = Window(**{k: unit[k] for k in ('start_date', 'end_date')})
        try:
            shop = next((s for s in shops(workspace) if s['id'] == unit['shop_id']), None)
            if not shop:
                raise api.ShopError('店铺已不在授权列表')
            if source in cache.LOCAL_SOURCES:
                from app.order_financial_summary import acknowledge
                acknowledge(workspace, shop['id'], 'analytics')
            job['active_source'] = {'shop': shop['name'], **unit}; heartbeat()
            def checkpoint(snapshot, counts):
                with store.db(write=True) as conn:
                    # Validate lease in the same transaction as the facts write.
                    save(conn)
                    cache.persist(conn, workspace, shop['id'], source, window, shop['timezone'], snapshot, reconcile=False)
                    if source=='finance' and snapshot.get('finance_resume'):
                        job.setdefault('source_cursors',{})[identity(unit)]=snapshot['finance_resume']
                    job['active_source'].update(counts)
                    job['data_version'] = time.time(); job['lease_until'] = time.time()+120; save(conn)
            async def read():
                async with asyncio.timeout(300):
                    return await fetch_source(workspace, shop, source, window, heartbeat, progress=checkpoint, **({'resume':job.get('source_cursors',{}).get(identity(unit))} if source=='finance' else {}))
            result = asyncio.run(read())
            with store.db(write=True) as conn:
                save(conn)
                affiliate_pages=result.pop('_affiliate_pages', None)
                affiliate_accepted=True
                if source=='affiliate' and affiliate_pages is not None:
                    from app import affiliate_orders
                    limits=bounds(window,shop['timezone'])
                    receipt=affiliate_orders.ingest(conn,workspace,shop['id'],affiliate_pages,limits['create_time_ge'],limits['create_time_lt'])
                    affiliate_accepted=receipt['complete']
                    result['complete']=result['complete'] and affiliate_accepted
                if not result.get('read_model') and affiliate_accepted:
                    cache.store_snapshot(conn, workspace, shop, source, window, result)
                store.put(conn, 'analytics_attempt', {'id': result['id'], 'status': 'complete' if result['complete'] else 'partial', 'attempted_at': time.time()}, workspace)
            if result.get('finance_resume'):
                job.setdefault('source_cursors',{})[identity(unit)]=result['finance_resume']
            else:
                job.get('source_cursors',{}).pop(identity(unit),None)
                job['completed'].append(identity(unit))
            if not result['complete'] and not result.get('finance_resume'):
                job.setdefault('partial_sources', []).append(identity(unit))
                if source in ('performance','videos') and result.get('data',{}).get('unavailable_reason'):
                    job.setdefault('excluded_from_order_period',[]).append(identity(unit))
            job['data_version'] = time.time()
        except Exception as exc:
            # Keep jobs recoverable and persist only safe diagnostics, including
            # unexpected upstream schema errors. Lease conflicts still fail save.
            job['errors'].append({**unit, 'message': '同步失败，请检查授权、接口权限和网络后重试', 'platform_code': exc.code if isinstance(exc, api.ShopAPIError) else None})
            with store.db(write=True) as conn:
                save(conn)
                store.put(conn, 'analytics_attempt', {'id': key(workspace,unit['shop_id'],source,window.start_date,window.end_date), 'status': 'failed', 'attempted_at': time.time(), 'platform_code': exc.code if isinstance(exc, api.ShopAPIError) else None}, workspace)
    job['progress'] = len(job['completed'])+len(job['errors'])
    finished = job['progress'] >= job['total']
    job['status'] = ('partial' if job['errors'] or job.get('partial_sources') else 'completed') if finished else ('history_queued' if job.get('history_sync') else 'queued')
    job.update(lease_until=0, active_source=None)
    if finished:
        job['finished_at'] = time.time()
    with store.db(write=True) as conn:
        save(conn)  # Check the lease before committing counters and the job together.
        if finished:
            from app import sync_monitor
            sync_monitor.record_job(conn, workspace, job, job_units(job))
            save(conn)
    return True


def ensure(workspace, window):
    """Reuse an active refresh, or enqueue missing windows once; never fabricate data."""
    selected = selected_shops(workspace, window)
    if not selected:
        raise ValueError('没有符合筛选条件的已授权店铺')
    selected_ids = {s['id'] for s in selected}
    from app import analytics_sync
    analytics_sync.register(workspace, selected)
    active = [j for j in store.list_records('analytics_job', workspace)
              if j['status'] in ('queued', 'running','history_queued')
              and j['window']['start_date'] == str(window.start_date)
              and j['window']['end_date'] == str(window.end_date)
              and selected_ids.issubset(set(j['shop_ids']))]
    missing = []
    for shop in selected:
        for label, period in comparison_periods(window):
            for source, snap in period_sources(workspace, shop, period, coverage_only=True).items():
                if snap is None or snap.get('missing_dates') or (source=='finance' and not snap.get('complete')):
                    missing.append({'shop_id': shop['id'], 'source': source, 'period': label,
                                    'start_date': str(period.start_date), 'end_date': str(period.end_date)})
    if active:
        chosen = min(active, key=lambda j: j['created_at'])
        with store.db(write=True) as conn:
            chosen = store.get(chosen['id'], 'analytics_job', workspace, conn)
            chosen.update(requested_at=time.time(), priority='interactive')
            store.put(conn, 'analytics_job', chosen, workspace)
        return {'job': public_job(chosen), 'missing': missing, 'reason': 'running'}
    if not missing:
        return {'job': None, 'missing': [], 'reason': 'ready'}
    unavailable=[]
    for entry in missing:
        attempt = store.get(key(workspace, entry['shop_id'], entry['source'], entry['start_date'], entry['end_date']), 'analytics_attempt', workspace)
        if attempt and entry['period']=='year_ago' and entry['source'] in ('performance','videos') and attempt.get('platform_code')==28001022 and time.time()-attempt.get('attempted_at',0)<86400:
            unavailable.append(entry);continue
        if attempt and attempt.get('status') == 'failed' and time.time() - attempt.get('attempted_at', 0) < 300:
            return {'job': None, 'missing': missing, 'reason': 'recent_failure', 'retry_after_seconds': max(1, int(300 - (time.time() - attempt['attempted_at'])))}
    if len(unavailable)==len(missing):return {'job':None,'missing':missing,'reason':'history_unavailable','unavailable':unavailable}
    return {'job': enqueue(workspace, window, only_missing=True), 'missing': missing, 'reason': 'enqueued'}
