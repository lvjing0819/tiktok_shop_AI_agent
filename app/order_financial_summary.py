"""Materialized order-grain read model; exclusively derived from the new captures.

Only statement transactions contribute money. Order-query snapshots and SKU
summaries are evidence/detail, never another set of payments to add. No API calls.
"""
import json
from app.database_update_rules import RULES as UPDATE_RULES
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo
from sqlalchemy import Table, Column, String, Text, Float, Integer, JSON, Index, select, update, or_
from sqlalchemy.exc import OperationalError
from app import store, order_ledger as raw, order_capture, finance_capture

POLICY = 'order-read-model-2026-12-13-v2'
TABLE_NAME = 'platform_order_financial_summaries_v1'
FIELD_SPEC = json.loads(Path(__file__).with_name('order_summary_fields.json').read_text())['fields']
DETAIL_FIELDS = {v['path']: v for v in FIELD_SPEC}
NAMES = {
    'revenue_amount': '订单结算收入合计', 'fee_tax_amount': '订单费用及税费合计',
    'shipping_cost_amount': '订单结算物流金额合计', 'net_settlement_amount': '累计净结算金额',
    'adjustment_details': '逐条调整明细（已包含于相应净结算）',
    'calculated_at': '汇总生成时间',
    'market': '店铺站点', 'shop_timezone': '店铺时区', 'order_create_date_local': '订单当地创建日期',
    'order_create_hour_local': '订单当地创建小时', 'order_status': '当前订单状态',
    'recipient_region': '收货省或州', 'order_currency': '订单币种', 'order_payment_amount': '订单支付金额',
    'item_quantity': '商品总件数', 'sku_count': '不同SKU数', 'sku_items': 'SKU及财务明细列表',
    'settlement_currency': '结算币种', 'financial_record_count': '关联财务流水数',
    'statement_ids': '关联结算单ID列表', 'order_settlement_amount': '普通订单流水净结算',
    'order_adjustment_amount': '订单级调整净额', 'platform_adjustment_amount': '平台原始调整金额合计',
    'compensation_amount': '赔付金额合计（已包含于净结算）', 'compensation_details': '逐笔赔付明细',
    'fee_occurrences': '费用发生笔数及字段返回覆盖', 'finance_status': '财务数据完整性',
    'order_observed_at': '订单数据观察时间', 'finance_observed_at': '财务数据观察时间',
    'source_version': '来源及计算规则版本校验值', 'sealed_order': '加密的看板订单投影',
    'payment_details': '加密的完整订单支付信息', 'payment_method_code': '支付方式代码',
    'payment_method_name': '支付方式名称', 'is_cod': '是否货到付款',
    'financial_items': '已归属订单的结算流水明细', 'amount_check': '订单财务交叉核对状态',
    **{v['column']: v['name'] for v in FIELD_SPEC},
}

summaries = Table(TABLE_NAME, store.metadata,
    Column('workspace', String(64), primary_key=True), Column('shop_id', String(40), primary_key=True),
    Column('order_id', String(40), primary_key=True), Column('market', String(8)),
    Column('shop_timezone', String(80)), Column('order_create_time', Float, nullable=False),
    Column('order_create_date_local', String(10)), Column('order_create_hour_local', Integer),
    Column('order_status', String(40)), Column('paid_time', Float), Column('collection_time', Float),
    Column('delivery_time', Float), Column('cancel_time', Float), Column('cancel_reason', Text),
    Column('cancellation_initiator', String(40)), Column('recipient_region', String(150)),
    Column('order_currency', String(3)), Column('order_payment_amount', Text), Column('sealed_order', Text, nullable=False),
    Column('payment_details', Text, nullable=False), Column('payment_method_code', String(100)),
    Column('payment_method_name', String(200)), Column('is_cod', Integer),
    Column('item_quantity', Integer, nullable=False), Column('sku_count', Integer, nullable=False),
    Column('sku_items', JSON, nullable=False), Column('settlement_currency', String(3)),
    Column('financial_record_count', Integer, nullable=False), Column('statement_ids', JSON, nullable=False),
    *[Column(k, Text) for k in ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount',
        'order_settlement_amount', 'order_adjustment_amount', 'platform_adjustment_amount',
        'net_settlement_amount', 'compensation_amount')],
    *[Column(v['column'], Text) for v in FIELD_SPEC],
    Column('fee_occurrences', JSON, nullable=False), Column('adjustment_details', JSON, nullable=False),
    Column('compensation_details', JSON, nullable=False), Column('financial_items', JSON, nullable=False),
    Column('finance_status', String(32), nullable=False), Column('amount_check', String(32), nullable=False),
    Column('order_observed_at', Float, nullable=False), Column('finance_observed_at', Float),
    Column('source_version', String(64), nullable=False), Column('calculated_at', Float, nullable=False))
Index('ix_order_summary_date', summaries.c.workspace, summaries.c.shop_id, summaries.c.order_create_time)
Index('ix_order_summary_state', summaries.c.workspace, summaries.c.shop_id, summaries.c.order_status)


class SummaryError(raw.LedgerError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def number(value):
    if value is None or isinstance(value, bool): return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError): return None


def total(values):
    values = [number(v) for v in values]
    return format(sum(values, Decimal(0)), 'f') if values and all(v is not None for v in values) else None


def local_transaction(function):
    return store.local_transaction(function)


def path_value(value, path):
    for part in path.split('.'):
        if not isinstance(value, dict) or part not in value: return None
        value = value[part]
    return value


def paths(value, prefix=''):
    if not isinstance(value, dict): return {prefix}
    result = set()
    for key, child in value.items():
        if key == 'supplementary_component': continue
        result.update(paths(child, prefix + '.' + key if prefix else key))
    return result


def cutover_id(workspace, shop_id): return raw.digest(['order_summary_cutover', workspace, shop_id])


def active(workspace, shop_id, conn=None):
    state = store.get(cutover_id(workspace, shop_id), 'order_summary_cutover', workspace, conn) or {}
    return state.get('status') == 'active'


def remember_query(conn, workspace, shop_id, order_id, status, observed_at, **evidence):
    identity = raw.digest([workspace,shop_id,order_id])
    previous = store.get(identity,'finance_query_state',workspace,conn) or {}
    if previous.get('observed_at',0)>observed_at:return
    state = dict(id=identity,shop_id=shop_id,order_id=order_id,status=status,
                 observed_at=observed_at,**evidence)
    if status==UPDATE_RULES['empty_outcome']:
        state['last_empty_at']=observed_at
    elif previous.get('last_empty_at'):
        state['last_empty_at']=previous['last_empty_at']
    store.put(conn,'finance_query_state',state,workspace)


def mark_dirty(conn, workspace, shop_id, order_id):
    if not order_id: return
    identity = raw.digest([workspace, shop_id, order_id])
    store.put(conn, 'order_summary_dirty', {'id': identity, 'shop_id': shop_id,
        'order_id': order_id, 'updated_at': time.time()}, workspace)


def projection_matches(saved, expected):
    if saved is None:return False
    from cryptography.fernet import InvalidToken
    for name,value in expected.items():
        if name=='calculated_at':continue
        if name in ('sealed_order','payment_details'):
            try:
                if raw.unseal(value)!=raw.unseal(saved[name]):return False
            except (InvalidToken,ValueError,TypeError):return False
        elif value!=saved[name]:return False
    return True


def rebuild(conn, workspace, shop, order_id, *, inspect_only=False):
    """Called in the source-write transaction or an explicitly isolated backfill."""
    shop_id = shop['id']
    clause = raw.key_clause(order_capture.headers, workspace, shop_id, order_id=order_id)
    header = conn.execute(select(order_capture.headers).where(*clause)).mappings().first()
    if not header: return None  # Finance can arrive first; its dirty record stays queued.
    lines = conn.execute(select(order_capture.items).where(*raw.key_clause(order_capture.items,
        workspace, shop_id, order_id=order_id)).order_by(order_capture.items.c.line_item_id)).mappings().all()
    header_value = raw.unseal(header['sealed'])
    from app.analytics_sources import clean_details
    order = clean_details({**header_value, 'line_items': [raw.unseal(v['sealed']) for v in lines]})
    zone = shop.get('timezone')
    if not zone: raise SummaryError('SUMMARY_MISSING_SHOP_TIMEZONE')
    created = datetime.fromtimestamp(header['create_time'], ZoneInfo(zone))
    sku_rows = conn.execute(select(finance_capture.summaries).where(*raw.key_clause(finance_capture.summaries,
        workspace, shop_id, order_id=order_id))).mappings().all()
    sku_finance = {r['sku_id']: dict(r) for r in sku_rows if r['status'] == 'ready'}
    skus = {}
    for line in order['line_items']:
        sku_id = str(line['sku_id'])
        sku = skus.setdefault(sku_id, {'sku_id': sku_id, 'product_id': line.get('product_id'),
            'seller_sku': line.get('seller_sku'), 'product_name': line.get('product_name'),
            'sku_name': line.get('sku_name'), 'quantity': 0, 'line_item_ids': [],
            'finance': {k: v for k, v in sku_finance.get(sku_id, {}).items()
                if k not in ('workspace', 'shop_id', 'order_id', 'sku_id')}})
        for key in ('product_id', 'seller_sku'):
            if sku[key] is not None and line.get(key) is not None and sku[key] != line[key]:
                raise SummaryError('SUMMARY_SKU_IDENTITY_CONFLICT')
        sku['quantity'] += line['unit_count']; sku['line_item_ids'].append(line['id'])
    if set(sku_finance) - set(skus): raise SummaryError('SUMMARY_FINANCIAL_SKU_NOT_IN_ORDER')
    # Use each scoped index separately. SQLite otherwise scans every shop
    # transaction for every order. UNION counts a multiply linked row once.
    tx_table=finance_capture.records
    queries=[select(tx_table.c.id).where(*raw.key_clause(tx_table,workspace,shop_id),column==order_id)
             for column in (tx_table.c.order_id,tx_table.c.adjustment_order_id,tx_table.c.associated_order_id)]
    linked_ids=queries[0].union(*queries[1:])
    records=conn.execute(select(tx_table).where(*raw.key_clause(tx_table,workspace,shop_id),
                         tx_table.c.id.in_(linked_ids)).order_by(tx_table.c.id)).mappings().all()
    transactions = []; versions = [POLICY, FIELD_SPEC, shop,
        header['content_hash'], [(v['line_item_id'], v['content_hash']) for v in lines],
        [(v['id'], v['content_hash']) for v in records],
        [(v['sku_id'], v['source_hash'], v['status']) for v in sku_rows]]
    for record in records:
        doc = raw.unseal(record['sealed']); value = doc['record']; context = doc.get('context', {})
        if value.get('type') not in finance_capture.KNOWN_TYPES: raise SummaryError('SUMMARY_UNKNOWN_TRANSACTION_TYPE')
        currency = value.get('currency') or context.get('currency')
        if not currency: raise SummaryError('SUMMARY_MISSING_CURRENCY')
        if not record['statement_id']: raise SummaryError('SUMMARY_MISSING_STATEMENT_ID')
        for name in ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount', 'adjustment_amount', 'settlement_amount'):
            if value.get(name) is not None and number(value[name]) is None:
                raise SummaryError('SUMMARY_INVALID_AMOUNT:' + name)
        from app.sku_statement_reconciliation import ZERO_PATHS
        unknown = set()
        for section in ('revenue_breakdown', 'fee_tax_breakdown', 'shipping_cost_breakdown'):
            unknown.update(p for p in paths(value.get(section, {}), section) if p not in DETAIL_FIELDS
                           and not (p in ZERO_PATHS and path_value(value,p)=='0'))
        if unknown: raise SummaryError('SUMMARY_UNKNOWN_DETAIL_FIELDS:' + ','.join(sorted(unknown)))
        allowed = {'id', 'type', 'order_id', 'adjustment_id', 'adjustment_order_id', 'associated_order_id',
            'order_create_time', 'revenue_amount', 'fee_tax_amount', 'shipping_cost_amount',
            'adjustment_amount', 'settlement_amount', 'revenue_breakdown', 'fee_tax_breakdown',
            'shipping_cost_breakdown', 'compensation_time'}
        tx = {k: v for k, v in value.items() if k in allowed}
        tx['shipping_cost_breakdown'] = {k: v for k, v in value.get('shipping_cost_breakdown', {}).items() if k != 'supplementary_component'}
        statement_time = context.get('create_time')
        tx.update(currency=currency, statement_id=record['statement_id'], linked_order_id=order_id,
            statement_generated_at=statement_time, compensation_time=value.get('compensation_time'),
            first_observed_at=record['observed_at'])
        parts = [number(value.get(k)) for k in ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount', 'adjustment_amount')]
        settled = number(value.get('settlement_amount'))
        if settled is None: raise SummaryError('SUMMARY_INVALID_SETTLEMENT_AMOUNT')
        if all(v is not None for v in parts) and sum(parts, Decimal(0)) != settled:
            raise SummaryError('SUMMARY_TRANSACTION_AMOUNT_MISMATCH')
        if value.get('type') in finance_capture.COMPENSATION_TYPES and \
                (any(v != Decimal(0) for v in parts[:3]) or parts[3] != settled):
            raise SummaryError('SUMMARY_REIMBURSEMENT_COMPONENTS_REQUIRE_REVIEW')
        transactions.append(tx)
    currencies = {v['currency'] for v in transactions}
    if len(currencies) > 1: raise SummaryError('SUMMARY_MULTIPLE_SETTLEMENT_CURRENCIES')
    ordinary = [r for r in transactions if r['type'] == 'ORDER']
    adjustments = [r for r in transactions if r['type'] != 'ORDER']
    compensation = [r for r in adjustments if r['type'] in finance_capture.COMPENSATION_TYPES]
    statement_ids = sorted({r['statement_id'] for r in transactions})
    details = lambda rows: [{'type': r['type'], 'amount': r['settlement_amount'],
        'adjustment_id': r.get('adjustment_id'), 'transaction_id': r['id'], 'statement_id': r['statement_id'],
        'settlement_time': r['statement_generated_at'], 'compensation_time': r['compensation_time']} for r in rows]
    # Compare native ORDER flows to the SKU projection by statement. Reimbursements
    # stay separate and never enter the SKU comparison or get added twice.
    check = 'not_available'
    if ordinary and sku_finance:
        bills = defaultdict(Decimal)
        sku_bills = defaultdict(Decimal)
        for tx in ordinary:
            bills[tx['statement_id']] += finance_capture.amount(tx['settlement_amount'])
        for sku in sku_finance.values():
            base = finance_capture.amount(sku['base_settlement_amount'])
            sku_bills[sku['base_statement_id']] += base
            for adjustment in sku['adjustment_details'] or []:
                value = finance_capture.amount(adjustment['amount'])
                sku_bills[adjustment['statement_id']] += value
                base += value
            if base != number(sku['net_settlement_amount']):
                raise SummaryError('SUMMARY_SKU_TOTAL_MISMATCH')
        check = 'matched' if bills == sku_bills else 'mismatch'
    from app.analytics_sources import key
    scope = store.get(key('finance_capture_v1', workspace, shop_id), 'finance_capture', workspace, conn) or {}
    job = store.get(key(scope.get('run_id'), 'order', order_id), 'finance_order_job', workspace, conn) if scope.get('run_id') else None
    query = store.get(raw.digest([workspace,shop_id,order_id]), 'finance_query_state', workspace, conn) or {}
    outcome = (job or {}).get('status')
    if outcome in (None,'queued','running'):outcome=query.get('status')
    adjustment_only = bool(transactions) and not ordinary and not sku_rows and outcome==UPDATE_RULES['empty_outcome']
    if adjustment_only: check = 'adjustment_only'
    finance_status = 'observed_partial' if transactions else (
        'not_returned' if outcome==UPDATE_RULES['empty_outcome'] else 'not_queried')
    valid_sku_snapshot = (set(sku_finance)==set(skus) and bool(sku_finance) and
        all(v['currency'] in currencies and v['quantity']==skus[k]['quantity'] for k,v in sku_finance.items()))
    if scope.get('status') in ('completed','completed_with_reviews') and (
            (check == 'matched' and valid_sku_snapshot) or adjustment_only):
        finance_status = 'complete'
    if outcome in ('retry','failed'): finance_status='query_failed'
    if outcome=='review':finance_status='review'
    if check == 'mismatch' or any(r['status'] == 'review' for r in sku_rows): finance_status = 'review'
    cache = conn.info.get('summary_pending_decisions')
    if not cache or cache[0] is not conn.get_transaction():
        cache = (conn.get_transaction(), {})
        conn.info['summary_pending_decisions'] = cache
    if workspace not in cache[1]:
        cache[1][workspace] = [json.loads(v) for v, in conn.execute(select(store.records.c.payload).where(
            store.records.c.kind == 'financial_decision', store.records.c.shop == workspace))]
    if any(d.get('shop_id') == shop_id and d.get('status') in ('pending', 'approved_pending_recheck') and
            ((d.get('business_key') or {}).get('order_id') == order_id or
             (d.get('business_key') or {}).get('statement_id') in statement_ids)
            for d in cache[1][workspace]):
        finance_status = 'review'
    versions.append(finance_status)
    versions.append(check)
    payment = order.get('payment') or {}
    values = dict(market=shop.get('region'), shop_timezone=zone, order_create_time=header['create_time'],
        order_create_date_local=created.date().isoformat(), order_create_hour_local=created.hour,
        order_status=order.get('status'), paid_time=order.get('paid_time'), collection_time=header_value.get('collection_time'),
        delivery_time=order.get('delivery_time'), cancel_time=order.get('cancel_time'), cancel_reason=order.get('cancel_reason'),
        cancellation_initiator=order.get('cancellation_initiator'), recipient_region=order.get('region'),
        order_currency=payment.get('currency'), order_payment_amount=payment.get('total_amount'), sealed_order=raw.seal(order),
        payment_details=raw.seal(header_value.get('payment') or {}), payment_method_code=header_value.get('payment_method_code'),
        payment_method_name=header_value.get('payment_method_name'), is_cod=header_value.get('is_cod'),
        item_quantity=sum(v['quantity'] for v in skus.values()), sku_count=len(skus), sku_items=list(skus.values()),
        settlement_currency=next(iter(currencies), None), financial_record_count=len(transactions), statement_ids=statement_ids,
        order_settlement_amount=total(r['settlement_amount'] for r in ordinary),
        order_adjustment_amount=total(r['settlement_amount'] for r in adjustments),
        net_settlement_amount=total(r['settlement_amount'] for r in transactions),
        compensation_amount=total(r['settlement_amount'] for r in compensation),
        adjustment_details=details(adjustments) + [dict(v, sku_id=s['sku_id'], included_in_order_settlement=True)
            for s in sku_rows if s['status'] == 'ready' for v in (s.get('adjustment_details') or [])],
        compensation_details=details(compensation), financial_items=transactions,
        fee_occurrences={}, finance_status=finance_status, amount_check=check,
        order_observed_at=header['observed_at'], finance_observed_at=max((r['observed_at'] for r in records), default=None),
        source_version=raw.digest(versions), calculated_at=time.time())
    for target, source in [('revenue_amount', 'revenue_amount'), ('fee_tax_amount', 'fee_tax_amount'),
            ('shipping_cost_amount', 'shipping_cost_amount'), ('platform_adjustment_amount', 'adjustment_amount')]:
        values[target] = total(r.get(source) for r in transactions)
    for path, spec in DETAIL_FIELDS.items():
        amounts = [path_value(tx, path) for tx in transactions]
        if any(v is not None and number(v) is None for v in amounts):
            raise SummaryError('SUMMARY_INVALID_DETAIL_AMOUNT:' + path)
        values[spec['column']] = total(amounts)
        values['fee_occurrences'][spec['column']] = {'known': sum(number(v) is not None for v in amounts),
            'records': len(amounts), 'nonzero': sum(number(v) not in (None, Decimal(0)) for v in amounts)}
    if inspect_only:return values
    target_clause = raw.key_clause(summaries, workspace, shop_id, order_id=order_id)
    old = conn.execute(select(summaries).where(*target_clause)).mappings().first()
    if old is None: conn.execute(summaries.insert().values(workspace=workspace, shop_id=shop_id, order_id=order_id, **values))
    elif not projection_matches(old,values): conn.execute(update(summaries).where(*target_clause).values(**values))
    # Verify the whole projection, not only its stored hash/net amount. A stale
    # value can exist even when a previous source hash was left unchanged.
    saved = conn.execute(select(summaries).where(*target_clause)).mappings().one()
    if not projection_matches(saved,values):raise SummaryError('SUMMARY_READBACK_MISMATCH')
    return values


def refresh_dirty(workspace, shops, limit=100, fence=None, on_verified=None):
    """Bounded project-service work. Errors keep their dirty request and evidence."""
    by_id = {s['id']: s for s in shops}; done = 0; errors = []
    dirty = [r for r in store.list_records('order_summary_dirty', workspace) if r.get('next_at', 0) <= time.time()][:limit]
    from sqlalchemy import delete
    for event in dirty:
        shop = by_id.get(event['shop_id'])
        if not shop: continue
        try:
            with store.db(write=True) as conn:
                if fence:fence(conn)
                prior = conn.execute(select(store.records.c.payload).where(store.records.c.kind == 'order_summary_dirty',
                    store.records.c.shop == workspace, store.records.c.id == event['id']).with_for_update()).scalar_one_or_none()
                if prior is None: continue
                current = json.loads(prior)
                result = rebuild(conn, workspace, shop, event['order_id'])
                if result is not None:
                    if on_verified:on_verified(conn,current,result)
                    conn.execute(delete(store.records).where(store.records.c.kind == 'order_summary_dirty',
                        store.records.c.shop == workspace, store.records.c.id == event['id'], store.records.c.payload == prior))
                    done += 1
                else:
                    current['next_at'] = time.time() + 60
                    store.put(conn, 'order_summary_dirty', current, workspace)
        except raw.LedgerError as exc:
            errors.append({'order_id': event['order_id'], 'code': str(exc)})
            with store.db(write=True) as conn:
                finance_capture.decision(conn, workspace, shop['id'], getattr(exc, 'code', 'SUMMARY_INVALID_SOURCE'),
                    {'order_id': event['order_id']}, {'message': str(exc), 'policy': POLICY})
                current = store.get(event['id'], 'order_summary_dirty', workspace, conn)
                if current:
                    current.update(next_at=time.time() + 300, error=str(exc))
                    store.put(conn, 'order_summary_dirty', current, workspace)
    return {'updated': done, 'errors': errors, 'queued': len(dirty)}


def queue_shop(conn, workspace, shop_id):
    ids = conn.execute(select(order_capture.headers.c.order_id).where(*raw.key_clause(order_capture.headers, workspace, shop_id)))
    for oid, in ids: mark_dirty(conn, workspace, shop_id, oid)


def acknowledge(workspace, shop_id, source):
    identity = raw.digest([workspace, shop_id, source])
    store.save({'id': identity, 'shop_id': shop_id, 'source': source, 'policy': POLICY,
        'loaded_at': time.time()}, 'order_summary_consumer', workspace)


def tick():
    from app.summary_service import helper_tick
    return helper_tick()


def build(workspace, shop, batch_size=25, progress=lambda event: None):
    """Resumable, bounded additive backfill; never reads any old business table."""
    from sqlalchemy import delete
    last = ''; count = 0; errors = []
    while True:
        def read_ids():
            with store.db() as conn:
                return list(conn.execute(select(order_capture.headers.c.order_id).where(
                    *raw.key_clause(order_capture.headers, workspace, shop['id']),
                    order_capture.headers.c.order_id > last).order_by(order_capture.headers.c.order_id).limit(batch_size)).scalars())
        ids = local_transaction(read_ids)
        if not ids: break
        def write_batch():
            built = 0; failures = []
            with store.db(write=True) as conn:
                for oid in ids:
                    try:
                        with conn.begin_nested():
                            dirty_id = raw.digest([workspace, shop['id'], oid])
                            prior = conn.execute(select(store.records.c.payload).where(store.records.c.kind == 'order_summary_dirty',
                                store.records.c.shop == workspace, store.records.c.id == dirty_id).with_for_update()).scalar_one_or_none()
                            result = rebuild(conn, workspace, shop, oid)
                            if result:
                                if prior is not None:
                                    conn.execute(delete(store.records).where(store.records.c.kind == 'order_summary_dirty',
                                        store.records.c.shop == workspace, store.records.c.id == dirty_id, store.records.c.payload == prior))
                                built += 1
                    except raw.LedgerError as exc:
                        failures.append({'order_id': oid, 'code': str(exc)})
                        mark_dirty(conn, workspace, shop['id'], oid)
                        finance_capture.decision(conn, workspace, shop['id'], getattr(exc, 'code', 'SUMMARY_INVALID_SOURCE'),
                            {'order_id': oid}, {'message': str(exc), 'policy': POLICY})
            return built, failures
        built, failures = local_transaction(write_batch)
        count += built; errors.extend(failures)
        last = ids[-1]
        progress({'shop_id': shop['id'], 'phase': 'materializing', 'processed': count, 'errors': len(errors)})
        time.sleep(0.01)  # Give normal capture/API writers an admission opportunity.
    return {'shop_id': shop['id'], 'built': count, 'errors': errors, 'policy': POLICY}



def retained_order_review(workspace, shop_id, state, conn):
    """A proven incremental conflict may read confirmed values, never approve new ones."""
    if state.get('status')!='conflict' or state.get('mode')!='incremental':return None
    baseline=state.get('previous_watermark')
    if type(baseline) not in (int,float) or baseline<=0:return None
    key=state.get('business_key') or {};oid=key.get('order_id')
    table_name=state.get('table');fields=state.get('changed_fields')
    if key.get('shop_id')!=shop_id or not oid or not fields or not state.get('sealed_conflict'):return None
    table=order_capture.headers if table_name==order_capture.headers.name else order_capture.items if table_name==order_capture.items.name else None
    if table is None or any(not isinstance(f,str) or f=='line_items.id 集合变化' for f in fields):return None
    ids={'order_id':oid}
    if table is order_capture.items:
        if not key.get('line_item_id'):return None
        ids['line_item_id']=key['line_item_id']
    from cryptography.fernet import InvalidToken
    try:
        previous=conn.execute(select(table).where(*raw.key_clause(table,workspace,shop_id,**ids))).mappings().first()
        projected=conn.execute(select(summaries).where(*raw.key_clause(summaries,workspace,shop_id,order_id=oid))).mappings().first()
        if previous is None or projected is None:return None
        saved=raw.unseal(previous['sealed']);evidence=raw.unseal(state['sealed_conflict'])
        before=evidence.get('before');after=evidence.get('after')
        if not isinstance(before,dict) or not isinstance(after,dict) or set(fields)!=set(before) or set(fields)!=set(after):return None
        if raw.digest(saved)!=previous['content_hash'] or any(saved.get(f)!=before[f] for f in fields):return None
        header=conn.execute(select(order_capture.headers).where(*raw.key_clause(order_capture.headers,workspace,shop_id,order_id=oid))).mappings().first()
        if header is None:return None
        # The confirmed order projection must still match its original source.
        confirmed=raw.unseal(header['sealed'])
        displayed=raw.unseal(projected['sealed_order'])
        if projected['order_status']!=header['status'] or projected['order_create_time']!=header['create_time']:return None
        expected_lines=list(conn.execute(select(order_capture.items).where(*raw.key_clause(order_capture.items,workspace,shop_id,order_id=oid))).mappings())
        from app.analytics_sources import clean_details
        if raw.digest(confirmed)!=header['content_hash']:return None
        original_lines=[raw.unseal(r['sealed']) for r in expected_lines]
        if any(raw.digest(v)!=r['content_hash'] for v,r in zip(original_lines,expected_lines)):return None
        expected_order=clean_details({**confirmed,'line_items':sorted(original_lines,key=lambda v:v['id'])})
        if expected_order!=displayed:return None
    except (InvalidToken,ValueError,KeyError,TypeError):return None
    return {'code':'ORDER_REVIEW_RETAINED','order_id':oid,'table':table_name,'fields':fields,
        'confirmed_through':baseline,'last_observed_at':header['observed_at'],
        'message':'订单待确认，暂按最后确认值展示；同步尚未更新到最新。'}


def readiness(workspace, shop_id, conn=None):
    if conn is None:
        with store.db() as connection: return readiness(workspace, shop_id, connection)
    from sqlalchemy import func
    from app.analytics_sources import key
    blockers = []; warnings=[]
    if conn.dialect.name != 'sqlite': blockers.append({'code': 'DATABASE_BACKEND_NOT_VERIFIED'})
    for kind, prefix in [('order_capture', 'order_capture_v1'), ('finance_capture', 'finance_capture_v1')]:
        state = store.get(key(prefix, workspace, shop_id), kind, workspace, conn) or {}
        retained=retained_order_review(workspace,shop_id,state,conn) if kind=='order_capture' else None
        if retained:warnings.append(retained)
        elif state.get('status') != 'completed': blockers.append({'code': kind.upper() + '_NOT_COMPLETED', 'status': state.get('status')})
        if state.get('raw_only'): blockers.append({'code': 'FINANCE_RAW_ONLY'})
    for source in ('orders', 'finance', 'analytics', 'analytics_api', 'summary_service'):
        receipt = store.get(raw.digest([workspace, shop_id, source]), 'order_summary_consumer', workspace, conn) or {}
        if receipt.get('policy') != POLICY: blockers.append({'code': 'CONSUMER_NOT_LOADED', 'source': source})
    count = lambda table: conn.execute(select(func.count()).select_from(table).where(*raw.key_clause(table, workspace, shop_id))).scalar_one()
    orders, rows = count(order_capture.headers), count(summaries)
    if orders != rows: blockers.append({'code': 'SUMMARY_ORDER_COUNT_MISMATCH', 'orders': orders, 'summaries': rows})
    bad = conn.execute(select(func.count()).select_from(summaries).where(*raw.key_clause(summaries, workspace, shop_id),
        summaries.c.finance_status.not_in(('complete', 'not_returned')))).scalar_one()
    if bad: blockers.append({'code': 'FINANCE_NOT_VERIFIED', 'orders': bad})
    # Explicitly linked finance without an order must never silently disappear.
    linked = set(conn.execute(select(finance_capture.records.c.order_id).where(*raw.key_clause(finance_capture.records,
        workspace, shop_id), finance_capture.records.c.order_id.is_not(None))).scalars())
    captured = set(conn.execute(select(order_capture.headers.c.order_id).where(*raw.key_clause(order_capture.headers, workspace, shop_id))).scalars())
    if linked - captured: blockers.append({'code': 'LINKED_ORDER_MISSING', 'orders': len(linked - captured)})
    for kind in ('order_summary_dirty', 'financial_decision', 'analytics_job', 'order_poll'):
        for payload, in conn.execute(select(store.records.c.payload).where(store.records.c.kind == kind, store.records.c.shop == workspace)):
            row = json.loads(payload)
            if kind == 'analytics_job':
                if row.get('status') in ('queued', 'running', 'history_queued'):
                    from app.analytics_sources import job_units, identity
                    try:
                        finished = set(row.get('completed', [])) | {identity(v) for v in row.get('errors', [])}
                        pending = [v for v in job_units(row) if v['shop_id'] == shop_id and
                            v['source'] in ('orders', 'finance') and identity(v) not in finished]
                        if pending:
                            blockers.append({'code': 'LEGACY_ANALYTICS_JOB_PENDING'}); break
                    except (KeyError, ValueError, TypeError):
                        blockers.append({'code': 'LEGACY_ANALYTICS_JOB_UNREADABLE'}); break
                continue
            if row.get('shop_id') != shop_id: continue
            if kind == 'order_summary_dirty': blockers.append({'code': 'SUMMARY_REFRESH_PENDING'}); break
            if kind == 'financial_decision' and row.get('status') in ('pending', 'approved_pending_recheck'):
                blockers.append({'code': 'FINANCIAL_DECISION_PENDING'}); break
            if kind == 'order_poll' and row.get('lease_until', 0) > time.time():
                blockers.append({'code': 'LEGACY_ORDER_POLL_RUNNING'}); break
    return {'shop_id': shop_id, 'orders': orders, 'summaries': rows, 'ready': not blockers,
        'blockers': blockers, 'warnings': warnings, 'active': active(workspace, shop_id, conn), 'policy': POLICY}


def _activate_verified(conn,workspace,shop_id,report):
    for kind in ('order_poll', 'analytics_poll'):
        for payload, in conn.execute(select(store.records.c.payload).where(store.records.c.kind == kind, store.records.c.shop == workspace)):
            row = json.loads(payload)
            if row.get('shop_id') == shop_id:
                row.update(enabled=False, stopped_at=time.time(), stop_reason=POLICY)
                store.put(conn, kind, row, workspace)
    store.put(conn, 'order_summary_cutover', {'id': cutover_id(workspace, shop_id), 'shop_id': shop_id,
        'policy': POLICY, 'status': 'active', 'verified_at': time.time(), 'row_count': report['summaries'], 'retained_order_reviews':report['warnings']}, workspace)
    if not active(workspace, shop_id, conn): raise SummaryError('SUMMARY_CUTOVER_READBACK_FAILED')
    return report


def activate(workspace,shop_id):
    # Individual cutovers are forbidden once a workspace migration is requested.
    if store.list_records('dashboard_source_migration',workspace):raise SummaryError('GROUP_MIGRATION_REQUIRED')
    with store.db(write=True) as conn:
        report=readiness(workspace,shop_id,conn)
        if not report['ready']:raise SummaryError('SUMMARY_CUTOVER_BLOCKED')
        return _activate_verified(conn,workspace,shop_id,report)


def snapshot(workspace, shop_id, source, window, zone):
    if source not in ('orders', 'finance') or not active(workspace, shop_id): return None
    return period_snapshots(workspace, shop_id, window, zone, (source,))[source]


def period_snapshots(workspace, shop_id, window, zone, sources=('orders', 'finance'), *, coverage_only=False):
    """Read an activated shop once per period. Never reuse rows across requests."""
    gate = store.get(cutover_id(workspace, shop_id), 'order_summary_cutover', workspace) or {}
    if gate.get('policy') != POLICY: raise SummaryError('SUMMARY_READER_POLICY_MISMATCH')
    from app.analytics_cache import limits
    lo, hi = limits(window, zone)
    columns = set()
    if 'orders' in sources and not coverage_only:
        columns.update(('sealed_order', 'order_observed_at'))
    if 'finance' in sources:
        columns.add('finance_status')
        if not coverage_only:
            columns.update(('financial_record_count', 'order_id', 'settlement_currency',
                'order_settlement_amount', 'revenue_amount', 'fee_tax_amount', 'shipping_cost_amount',
                'financial_items', 'net_settlement_amount', 'statement_ids', 'finance_observed_at'))
            columns.update(spec['column'] for spec in FIELD_SPEC)
    with store.db() as conn:
        rows = conn.execute(select(*(summaries.c[name] for name in sorted(columns))).where(*raw.key_clause(summaries, workspace, shop_id),
            summaries.c.order_create_time >= lo, summaries.c.order_create_time < hi)).mappings().all()
        dirty = any(json.loads(v).get('shop_id') == shop_id for v, in conn.execute(select(store.records.c.payload).where(
            store.records.c.kind == 'order_summary_dirty', store.records.c.shop == workspace)))
        from app.analytics_sources import key
        captures = {}
        for source in sources:
            kind = 'order_capture' if source == 'orders' else 'finance_capture'
            captures[source] = store.get(key(kind + '_v1', workspace, shop_id), kind, workspace, conn) or {}
        review = (retained_order_review(workspace, shop_id, captures['orders'], conn)
                  if 'orders' in sources and not coverage_only else None)
    result = {}
    for source, capture in captures.items():
        complete = not dirty and capture.get('status') == 'completed' and (
            source == 'orders' or all(r['finance_status'] in ('complete', 'not_returned') for r in rows))
        if coverage_only:
            result[source] = {'complete': complete}
        else:
            fallback = capture.get('finished_at') or capture.get('to_time') or 0
            result[source] = _snapshot_rows(shop_id, source, window, rows, fallback, complete,
                                            review if source == 'orders' else None)
    return result


def _snapshot_rows(shop_id, source, window, rows, fallback_time, complete, review):
    if source == 'orders':
        data = {'rows': [raw.unseal(r['sealed_order']) for r in rows]}
        stamp = min((r['order_observed_at'] for r in rows), default=fallback_time)
    else:
        aggregated = []; linked = []
        for r in rows:
            if r['financial_record_count']:
                breakdown = {'fee': {}, 'tax': {}}; shipping = {}; revenue = {}
                for spec in FIELD_SPEC:
                    group = spec['category']; value = r[spec['column']]; name = spec['path'].split('.')[-1]
                    (breakdown[group] if group in ('fee', 'tax') else shipping if group == 'shipping' else revenue)[name] = value
                if r['order_settlement_amount'] is not None:
                    aggregated.append({'order_id': r['order_id'], 'type': 'ORDER', 'currency': r['settlement_currency'],
                        'settlement_amount': r['order_settlement_amount'], 'revenue_amount': r['revenue_amount'],
                        'fee_tax_amount': r['fee_tax_amount'], 'shipping_cost_amount': r['shipping_cost_amount'],
                        'fee_tax_breakdown': breakdown, 'shipping_cost_breakdown': shipping, 'revenue_breakdown': revenue})
                aggregated.extend(t for t in r['financial_items'] if t['type'] != 'ORDER')
            linked.append({'order_id': r['order_id'], 'currency': r['settlement_currency'],
                'net': r['net_settlement_amount'], 'financial_record_count': r['financial_record_count']})
        data = {'rows': aggregated, 'summaries': linked, 'canonical': True, 'order_summary': True,
            'statement_ids': sorted({s for r in rows for s in r['statement_ids']}),
            'financial_record_count': sum(r['financial_record_count'] for r in rows),
            'financial_totals': {currency: {name: total(r[name] for r in rows
                if r['financial_record_count'] and r['settlement_currency'] == currency)
                for name in ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount')}
                for currency in {r['settlement_currency'] for r in rows if r['financial_record_count']}},
            'cohort_order_count': len(rows), 'unsettled_order_count': sum(not r['financial_record_count'] for r in rows),
            'date_basis': 'order_created_date_local_v2'}
        stamp = min((r['finance_observed_at'] for r in rows if r['finance_observed_at']), default=fallback_time)
    return {'shop_id': shop_id, 'source': source, 'storage': TABLE_NAME, 'data': data,
        'complete': complete,
        'retrieved_at': stamp, 'evidence': [{'policy': POLICY}],
        'pending_order_reviews':[review] if review else [],
        'data_warning':review['message']+' 订单 '+review['order_id'] if review else None,
        'start_date': str(window.start_date), 'end_date': str(window.end_date)}
