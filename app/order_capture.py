"""Lossless order/header capture. No finance writes and no implicit overwrites."""
import asyncio
import time
from uuid import uuid4
from sqlalchemy import Table, Column, String, Text, Float, Index, select, update
from app import store, order_ledger as raw, analytics_sources as source

headers = Table('platform_order_headers_v1', store.metadata,
    Column('workspace', String(64), primary_key=True), Column('shop_id', String(40), primary_key=True),
    Column('order_id', String(40), primary_key=True), Column('create_time', Float, nullable=False),
    Column('status', String(40)), Column('sealed', Text, nullable=False),
    Column('content_hash', String(64), nullable=False), Column('observed_at', Float, nullable=False))
items = Table('platform_order_line_items_v1', store.metadata,
    Column('workspace', String(64), primary_key=True), Column('shop_id', String(40), primary_key=True),
    Column('order_id', String(40), primary_key=True), Column('line_item_id', String(40), primary_key=True),
    Column('sku_id', String(40), nullable=False), Column('seller_sku', String(200)),
    Column('sealed', Text, nullable=False), Column('content_hash', String(64), nullable=False),
    Column('observed_at', Float, nullable=False))
Index('ix_order_capture_sku', items.c.workspace, items.c.shop_id, items.c.sku_id)
Index('ix_order_capture_seller_sku', items.c.workspace, items.c.shop_id, items.c.seller_sku)
Index('ix_order_capture_created', headers.c.workspace, headers.c.shop_id, headers.c.create_time)
INTERVAL = 4 * 3600
OVERLAP = 86400
WINDOW = 7 * 86400
POLICY = '2026-12-09-order-tracking-fill-v4'
from app.order_evidence import DIRECT as APPROVED_FIELDS,REGISTRY


def tracking_fill(before, after):
    return before in (None, '') and isinstance(after, str) and bool(after.strip())


def policy_fields(workspace,shop_id,table,conn=None):
    if not workspace or not shop_id:return set()
    from app.order_policy_runtime import policy_id
    from app.field_rules import effective
    policy=store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}
    return {f for rule in effective(policy) if rule['table']==table for f in rule['fields']}


def extra_fields(workspace,shop_id,conn=None):return policy_fields(workspace,shop_id,headers.name,conn)


def changes_allowed(table_name,before,after,fields,workspace=None,shop_id=None,conn=None,*,order=None):
    if table_name not in APPROVED_FIELDS:return False
    status_rule=REGISTRY['common']['status']
    if table_name==headers.name and status_rule['field'] in fields and before.get(status_rule['field'])==status_rule['reject_from'] and after.get(status_rule['field'])!=status_rule['unless_to']:return False
    from app.field_rules import valid_value
    from app.order_evidence import preserve_when_absent
    for field in set(fields)&APPROVED_FIELDS[table_name]:
        if preserve_when_absent(table_name,field,after):continue
        if field not in after or not valid_value(REGISTRY['common']['direct_types'][table_name][field],after[field]):return False
    unexpected=set(fields)-APPROVED_FIELDS[table_name]
    if workspace and shop_id and unexpected:
        from app.order_policy_runtime import policy_id
        from app.field_rules import permitted
        policy=store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}
        unexpected-=permitted(policy,table_name,before,after,unexpected,order)
    if 'tracking_number' in unexpected and tracking_fill(before.get('tracking_number'),after.get('tracking_number')):unexpected.remove('tracking_number')
    return not unexpected


def evaluate_change(table_name,before,after,fields,workspace=None,shop_id=None,conn=None,*,complete=True,order=None):
    from app.order_evidence import inspect
    from app.field_rules import effective
    from app.order_policy_runtime import policy_id
    policy=store.get(policy_id(workspace=workspace),'order_update_policy',workspace,conn) if workspace else None
    candidates=[r for r in effective(policy or {}) if r['table']==table_name and set(fields)&set(r['fields'])]
    if any(r['mode']=='matched_cancellation' for r in candidates):
        if not order:
            return {'status':'missing_evidence','allowed':False,'required_fields':REGISTRY['checks']['matched_cancellation']['requires'],
                    'missing':[{'source':'official_api','field':'line_items','name':'完整订单和商品明细'}],
                    'message':'需重新查询完整订单，核对全部商品的取消信息。'}
        # The line has cancel_user, not the header's status and cancellation_initiator.
        from app.field_rules import matching_cancellation
        if not matching_cancellation(order):
            return {'status':'needs_confirmation','allowed':False,'missing':[],
                    'message':'取消状态、原因、时间或商品明细与公共规则不符。'}
        if table_name==items.name:
            after={**after,'status':order['status'],'cancellation_initiator':order['cancellation_initiator']}
    checks=[inspect(table_name,before,after,fields,r,complete=complete) for r in candidates or [None]]
    ready=next((c for c in checks if c['status']=='evidence_complete'),None)
    if ready:
        allowed=changes_allowed(table_name,before,after,fields,workspace,shop_id,conn,order=order)
        return {**ready,'status':'allowed' if allowed else 'needs_confirmation','allowed':allowed,
            'message':'符合公共规则。' if allowed else '证据已取得；本次变化需要确认。'}
    missing={ (m['source'],m['field']):m for c in checks for m in c['missing'] }
    return {**checks[0],'allowed':False,'missing':list(missing.values())}


def recoverable_conflict(workspace, shop_id, state):
    fields = set(state.get('changed_fields', []))
    table_name = state.get('table')
    if not fields or table_name not in APPROVED_FIELDS:
        return False
    unexpected = fields - APPROVED_FIELDS[table_name]
    unexpected -= policy_fields(workspace,shop_id,table_name)
    if not unexpected:
        return True
    if unexpected != {'tracking_number'}:
        return False
    # Never reopen a replacement/clearing conflict for an existing nonempty
    # number. An empty original may be reread, but the live value is checked
    # again by persist; no value is approved merely by reopening a job.
    table = headers if table_name == headers.name else items
    key = state.get('business_key') or {}
    if not key.get('order_id') or table is items and not key.get('line_item_id'):
        return False
    identity = {'order_id': key['order_id']}
    if table is items:
        identity['line_item_id'] = key['line_item_id']
    with store.db() as conn:
        previous = conn.execute(select(table.c.sealed).where(*raw.key_clause(table, workspace, shop_id, **identity))).scalar_one_or_none()
    return previous is not None and raw.unseal(previous).get('tracking_number') in (None, '')


COLLECTION_CLEAR = 'buyer_cancel_cleared_on_collection'


def cleared_on_collection(before, old_lines, order):
    """Require one complete, consistent order transition before accepting omitted cancellation fields."""
    empty = (None, '')
    reason = before.get('cancel_reason')
    lines = order.get('line_items')
    if not (before.get('id') and before['id']==order.get('id')
            and before.get('status')=='AWAITING_COLLECTION' and order.get('status')=='IN_TRANSIT'
            and before.get('collection_time') in (None,0)
            and before.get('cancellation_initiator')=='BUYER' and isinstance(reason,str) and reason.strip()
            and all(r.get('cancel_time') in (None,0) for r in (before,order))
            and order.get('cancel_reason') in empty and order.get('cancellation_initiator') in empty
            and isinstance(lines,list) and lines and len(lines)==len(old_lines)):
        return False
    times = [before.get('create_time'),before.get('update_time'),order.get('collection_time'),order.get('update_time')]
    if (not all(type(t) is int and 0<t<10**12 for t in times)
            or times!=sorted(times) or order.get('create_time')!=times[0]):
        return False
    prior = {v.get('id'):v for v in old_lines}
    for line in lines:
        prev=prior.pop(line.get('id'),None)
        if not (prev and line.get('id') and line.get('sku_id') and line['sku_id']==prev.get('sku_id')
                and prev.get('display_status')=='AWAITING_COLLECTION' and line.get('display_status')=='IN_TRANSIT'
                and prev.get('cancel_user')=='BUYER' and prev.get('cancel_reason')==reason
                and line.get('cancel_user') in empty and line.get('cancel_reason') in empty):
            return False
    return not prior


def persist(conn, workspace, shop_id, order):
    """Caller commits a complete page atomically, including both tables."""
    oid = raw.identifier(order.get('id'), '订单 ID')
    lines = raw.validate_items(order)
    created = raw.timestamp(order.get('create_time'), '订单创建时间')
    if created is None:
        raise raw.LedgerError('订单创建时间缺失')
    public = {k: v for k, v in order.items() if k != 'line_items'}
    from app.field_catalog import register
    register(conn,workspace,headers.name,public)
    for line in lines:register(conn,workspace,items.name,line)
    old = conn.execute(select(headers).where(*raw.key_clause(headers, workspace, shop_id, order_id=oid))).mappings().first()
    existing = conn.execute(select(items).where(*raw.key_clause(items, workspace, shop_id, order_id=oid))).mappings().all()
    if old:
        from app.order_evidence import preserve_when_absent, preserve_empty_tracking
        original=raw.unseal(old['sealed'])
        public.update({f:v for f,v in original.items() if preserve_when_absent(headers.name,f,public)})
        from app.order_ignored_changes import filter_value
        public=filter_value(conn,workspace,shop_id,oid,headers.name,None,raw.unseal(old['sealed']),public)
        previous_lines={r['line_item_id']:r for r in existing}
        lines=[filter_value(conn,workspace,shop_id,oid,items.name,line['id'],raw.unseal(previous_lines[line['id']]['sealed']),line) if line['id'] in previous_lines else line for line in lines]
        public=preserve_empty_tracking(original,public)
        lines=[preserve_empty_tracking(raw.unseal(previous_lines[line['id']]['sealed']),line)
               if line['id'] in previous_lines else line for line in lines]
        changes = []
        clearing = {}
        if (original.get('cancellation_initiator')=='BUYER'
                and cleared_on_collection(original,[raw.unseal(r['sealed']) for r in existing],order)
                and public.get('status')==order['status'] and public.get('collection_time')==order['collection_time']
                and all(public.get(k)==order.get(k) for k in ('cancel_reason','cancellation_initiator','update_time'))
                and lines==order['line_items']):
            clearing={headers.name:{'cancel_reason','cancellation_initiator'},items.name:{'cancel_reason','cancel_user'}}
        def check(table, previous, value, identity):
            before = raw.unseal(previous['sealed'])
            fields = sorted(k for k in set(before) | set(value) if before.get(k) != value.get(k))
            remaining = [k for k in fields if k not in clearing.get(table.name,())]
            if not changes_allowed(table.name, before, value, remaining, workspace, shop_id, conn, order=order):
                exc = raw.IdentityConflict(table.name, identity, fields)
                exc.sealed_conflict = raw.seal({'before': {k: before.get(k) for k in fields},
                    'after': {k: value.get(k) for k in fields}})
                from app.order_evidence import VERSION
                exc.sealed_context=raw.seal({'protocol':VERSION,'workspace':workspace,'table':table.name,'shop_id':shop_id,
                    'business_key':identity,'before':before,'after':value,'complete':True,'captured_at':time.time()})
                raise exc
            if fields:
                changes.append((table, previous, value, fields, identity))
        check(headers, old, public, {'shop_id': shop_id, 'order_id': oid})
        by_id = {r['line_item_id']: r for r in existing}
        if set(by_id) != {r['id'] for r in lines}:
            raise raw.IdentityConflict(items.name, {'shop_id': shop_id, 'order_id': oid}, ['line_items.id 集合变化'])
        for line in lines:
            check(items, by_id[line['id']], line,
                {'shop_id': shop_id, 'order_id': oid, 'line_item_id': line['id']})
        for table, previous, value, fields, identity in changes:
            before = raw.unseal(previous['sealed'])
            # Encrypted before/after evidence and update commit together.
            store.put(conn, 'order_field_change', {'id': str(uuid4()), 'table': table.name,
                'business_key': identity, 'fields': fields, 'policy': COLLECTION_CLEAR if clearing else POLICY,
                'observed_at': time.time(), 'sealed_change': raw.seal({
                    'before': {k: before.get(k) for k in fields},
                    'after': {k: value.get(k) for k in fields}})}, workspace)
            clause = [table.c[k] == previous[k] for k in table.primary_key.columns.keys()]
            values = {'sealed': raw.seal(value), 'content_hash': raw.digest(value), 'observed_at': time.time()}
            if table is headers:
                values['status'] = value.get('status')
            conn.execute(update(table).where(*clause).values(**values))
            from app.order_policy_runtime import register_hit
            register_hit(conn,workspace,shop_id,oid,fields,table.name,before,value,order=order)
        if changes:
            from app.order_financial_summary import mark_dirty
            mark_dirty(conn, workspace, shop_id, oid)
        return False
    if existing:
        raise raw.LedgerError('孤立商品明细，停止同步')
    observed = time.time()
    conn.execute(headers.insert().values(workspace=workspace, shop_id=shop_id, order_id=oid,
        create_time=created, status=order.get('status'), sealed=raw.seal(public),
        content_hash=raw.digest(public), observed_at=observed))
    for line in lines:
        conn.execute(items.insert().values(workspace=workspace, shop_id=shop_id, order_id=oid,
            line_item_id=line['id'], sku_id=line['sku_id'], seller_sku=line.get('seller_sku'),
            sealed=raw.seal(line), content_hash=raw.digest(line), observed_at=observed))
    from app.order_financial_summary import mark_dirty
    mark_dirty(conn, workspace, shop_id, oid)
    return True


async def call(workspace, shop_id, path, query, body=None):
    # Existing gateway handles token refresh and bounded transient retries.
    return await source.request(workspace, shop_id, path, query, body)


async def sync(workspace, shop_id, *, now=None, progress=lambda state: None):
    from app.order_financial_summary import acknowledge as acknowledge_summary
    acknowledge_summary(workspace, shop_id, 'orders')
    from app.order_policy_runtime import acknowledge
    acknowledge(workspace,shop_id)
    pending=[r for r in store.list_records('database_resolution',workspace) if r.get('shop_id')==shop_id and r.get('writes_committed') and not r.get('verified')]
    # The consumer acknowledges first; the shared verifier can then finish the
    # handoff before normal sync resumes. It never replays a business update.
    if pending:
        from app.database_resolution import verify
        for event in pending:
            if event.get('lease_until',0)<=time.time():verify(workspace,event['id'])
    cutoff = int(time.time() if now is None else now)
    key = source.key('order_capture_v1', workspace, shop_id)
    state = store.get(key, 'order_capture', workspace)
    if state and any(not (store.get(r['id'],'database_resolution',workspace) or {}).get('verified') for r in pending):
        return state
    if state and state.get('status') == 'conflict':
        if not recoverable_conflict(workspace, shop_id, state):
            return state
        state['status'] = 'retry'
        state['resolved_policy'] = POLICY
        store.save(state, 'order_capture', workspace)
    if (state and state.get('status') == 'completed'
            and min(state['next_at'], state['watermark'] + INTERVAL) > cutoff):
        return state
    if not state or state.get('status') == 'completed':
        previous = state
        if previous:
            start = max(0, previous['watermark'] - OVERLAP)
        else:
            first = await call(workspace, shop_id, '/order/202309/orders/search',
                {'page_size': '1', 'sort_field': 'create_time', 'sort_order': 'ASC'}, {})
            data = first['data']; rows = data.get('orders')
            if rows is None and data.get('total_count') == 0:
                rows = []
            if not isinstance(rows, list):
                raise raw.LedgerError('无法验证最早订单，不推断开店日期')
            start = int(rows[0]['create_time']) if rows else cutoff
        state = {'id': key, 'shop_id': shop_id, 'mode': 'incremental' if previous else 'full',
            'from_time': start, 'to_time': cutoff, 'cursor': start, 'page_token': '',
            'page_seen_ids': [], 'page_count': 0, 'orders_seen': 0, 'orders_inserted': 0,
            'started_at': time.time(), 'status': 'running', 'previous_watermark': previous.get('watermark') if previous else None}
        store.save(state, 'order_capture', workspace)
    def save(**updates):
        state.update(updates); store.save(state, 'order_capture', workspace); progress(state)
    try:
        save(status='running', error=None)
        while state['cursor'] < state['to_time']:
            lo = state['cursor']; hi = min(lo + WINDOW, state['to_time'])
            token = state.get('page_token', '')
            response = await call(workspace, shop_id, '/order/202309/orders/search',
                {'page_size': '100', 'sort_field': 'create_time', 'sort_order': 'ASC',
                 **({'page_token': token} if token else {})}, {'create_time_ge': lo, 'create_time_lt': hi})
            data = response['data']; rows = data.get('orders')
            if rows is None and data.get('total_count') == 0:
                rows = []
            # TikTok may emit a redundant next-page token on the final full page.
            # Its terminal response omits `orders`; accept only when the exact
            # advertised count has already been committed, never guess missing rows.
            if (rows is None and token and not data.get('next_page_token')
                    and isinstance(data.get('total_count'), int)
                    and data['total_count'] == state.get('page_count') == state.get('page_expected')):
                rows = []
            if not isinstance(rows, list):
                raise raw.LedgerError('订单分页列表缺失')
            ids = [raw.identifier(r.get('id'), '订单 ID') for r in rows]
            seen = set(state.get('page_seen_ids', []))
            if len(set(ids)) != len(ids) or seen.intersection(ids):
                raise raw.IdentityConflict('order_pagination', {'shop_id': shop_id}, ['分页重复订单 ID'])
            for row in rows:
                if not lo <= row['create_time'] < hi:
                    raise raw.LedgerError('订单超出所查询的半开时间区间')
            total = data.get('total_count')
            if state.get('page_expected') is not None and total != state['page_expected']:
                raise raw.LedgerError('分页期间订单总数变化，不推进游标')
            following = data.get('next_page_token') or ''
            if following and (following == token or following in state.get('used_tokens', [])):
                raise raw.LedgerError('分页游标循环')
            count = state.get('page_count', 0) + len(rows)
            if not following and isinstance(total, int) and count != total:
                raise raw.LedgerError('分页数量不完整，不推进游标')
            details = []
            for offset in range(0, len(ids), 50):
                batch = ids[offset:offset+50]
                reply = await call(workspace, shop_id, '/order/202507/orders', {'ids': ','.join(batch)})
                full = reply['data'].get('orders')
                if not isinstance(full, list) or len(full) != len(batch) or {r.get('id') for r in full} != set(batch):
                    raise raw.LedgerError('订单详情与请求集合不一致')
                for order in full:
                    if not lo <= order.get('create_time', -1) < hi:
                        raise raw.LedgerError('订单详情创建时间越界')
                details.extend(full)
            # Data and next-page checkpoint share one transaction.
            with store.db(write=True) as conn:
                added = sum(persist(conn, workspace, shop_id, order) for order in details)
                checkpoint = {**state, 'orders_seen': state['orders_seen'] + len(details),
                    'orders_inserted': state['orders_inserted'] + added}
                if following:
                    checkpoint.update(page_token=following, page_seen_ids=sorted(seen | set(ids)), page_count=count,
                        page_expected=total, used_tokens=state.get('used_tokens', []) + [token])
                else:
                    checkpoint.update(cursor=hi, page_token='', page_seen_ids=[], page_count=0, page_expected=None, used_tokens=[])
                store.put(conn, 'order_capture', checkpoint, workspace)
            state.update(checkpoint)
            progress(state)
            await asyncio.sleep(0.1)
        save(status='completed', watermark=state['to_time'], finished_at=time.time(), next_at=state['to_time']+INTERVAL,
            error=None, error_detail=None, error_info=None, table=None, business_key=None, changed_fields=None, sealed_conflict=None,sealed_context=None)
    except raw.IdentityConflict as exc:
        save(status='conflict', error='BUSINESS_KEY_CONFLICT', error_info={'code':'ORDER_REVIEW_REQUIRED'}, table=exc.table, business_key=exc.key, changed_fields=exc.fields,
             sealed_conflict=getattr(exc, 'sealed_conflict', None),sealed_context=getattr(exc,'sealed_context',None))
    except Exception as exc:
        from app.failure_policy import exception_data
        classified = exception_data(exc)
        info = {k:classified[k] for k in ('code','http_status','error_origin','database_error_code','database_error_name','database_transaction_stage','database_rollback_confirmed') if k in classified}
        if type(getattr(exc,'code',None)) is int:info['upstream_code']=exc.code
        save(status='retry', error=type(exc).__name__, error_info=info, error_detail=str(exc) if isinstance(exc, raw.LedgerError) else None)
        raise
    return state
