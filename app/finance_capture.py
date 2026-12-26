"""Approved raw finance capture and conservative order/SKU derivation.

Raw API records are immutable. Unrecognised situations become durable decisions;
they never grant permission to merge, allocate or overwrite financial amounts.
"""
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from sqlalchemy import Table, Column, String, Text, Float, Integer, Index, JSON, inspect, select, update, delete
from app import store, order_ledger as raw

from app.raw_financial_records import records
summaries = Table('platform_order_sku_financial_summaries_v1', store.metadata,
    Column('workspace', String(64), primary_key=True), Column('shop_id', String(40), primary_key=True),
    Column('order_id', String(40), primary_key=True), Column('sku_id', String(40), primary_key=True),
    Column('order_create_time', Float), Column('currency', String(3)),
    Column('product_name', Text), Column('sku_name', String(300)), Column('quantity', Integer),
    Column('base_revenue_amount', Text), Column('base_fee_tax_amount', Text),
    Column('base_shipping_cost_amount', Text), Column('base_settlement_amount', Text),
    Column('base_statement_id', String(40)), Column('adjustment_amount', Text),
    Column('adjustment_type', String(80)), Column('adjustment_statement_id', String(40)),
    Column('adjustment_details', JSON),
    Column('net_settlement_amount', Text), Column('status', String(20), nullable=False),
    Column('source_hash', String(64), nullable=False), Column('calculated_at', Float, nullable=False))
Index('ix_finance_sku_date', summaries.c.workspace, summaries.c.shop_id, summaries.c.sku_id, summaries.c.order_create_time)
POLICY = '2026-12-09-finance-explicit-shipping-adjustment-v8'
SOURCES = {'statement', 'statement_transaction', 'order_financial'}
COMPENSATION_TYPES = {'PLATFORM_REIMBURSEMENT', 'LOGISTICS_REIMBURSEMENT', 'SATISFACTION_SUBSIDY'}
KNOWN_TYPES = {'ORDER', *COMPENSATION_TYPES}



def install(engine):
    """Append the approved detail-list column; copy existing single metadata only."""
    if 'adjustment_details' in {c['name'] for c in inspect(engine).get_columns(summaries.name)}:
        return
    with engine.connect() as conn:
        if engine.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            conn.begin()
        try:
            if 'adjustment_details' not in {c['name'] for c in inspect(conn).get_columns(summaries.name)}:
                if engine.dialect.name == 'postgresql':
                    conn.exec_driver_sql('ALTER TABLE platform_order_sku_financial_summaries_v1 ADD COLUMN IF NOT EXISTS adjustment_details JSON')
                else:
                    conn.exec_driver_sql('ALTER TABLE platform_order_sku_financial_summaries_v1 ADD COLUMN adjustment_details JSON')
                # This is representation migration of this capture's accepted
                # single-adjustment metadata, not a new monetary calculation.
                for row in conn.execute(select(summaries)).mappings().all():
                    details = [] if row['adjustment_amount'] is None else [{'type': row['adjustment_type'],
                        'amount': row['adjustment_amount'], 'statement_id': row['adjustment_statement_id']}]
                    conn.execute(update(summaries).where(*raw.key_clause(summaries, row['workspace'], row['shop_id'],
                        order_id=row['order_id'], sku_id=row['sku_id'])).values(adjustment_details=details))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


class ReviewRequired(raw.LedgerError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def amount(value):
    if isinstance(value, bool) or value is None:
        raise ReviewRequired('MISSING_OR_INVALID_AMOUNT')
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ReviewRequired('MISSING_OR_INVALID_AMOUNT') from None
    if not number.is_finite():
        raise ReviewRequired('MISSING_OR_INVALID_AMOUNT')
    return number


def zero_tree(value):
    """Only numeric zeros are accepted. Missing/unknown shapes are not guessed."""
    if isinstance(value, dict):
        return all(zero_tree(v) for v in value.values())
    if isinstance(value, list):
        return all(zero_tree(v) for v in value)
    return amount(value) == 0


def decision(conn, workspace, shop_id, code, key, evidence):
    conn.info.pop('summary_pending_decisions', None)
    identity = raw.digest([workspace, shop_id, code, key, evidence])
    previous = store.get(identity, 'financial_decision', workspace, conn)
    if previous:
        return identity
    store.put(conn, 'financial_decision', {'id': identity, 'shop_id': shop_id, 'code': code,
        'business_key': key, 'status': 'pending', 'policy': POLICY, 'created_at': time.time(),
        'sealed_evidence': raw.seal(evidence)}, workspace)
    return identity


def invalidate_order(conn, workspace, shop_id, order_id):
    if order_id:
        conn.execute(update(summaries).where(*raw.key_clause(summaries, workspace, shop_id, order_id=order_id))
            .values(status='review'))
        from app.order_financial_summary import mark_dirty
        mark_dirty(conn, workspace, shop_id, order_id)


def store_raw(conn, workspace, shop_id, source, source_id, value, *, context=None, order_id=None, statement_id=None):
    raise raw.LedgerError('旧财务混合原文写入入口已停用；新表仅允许按平台流水ID写入，请使用raw_financial_records.insert并提供结算单付款信息')


def store_flow(conn, workspace, shop_id, statement_id, transaction, envelope):
    order = transaction.get('order_id') or transaction.get('adjustment_order_id') or transaction.get('associated_order_id')
    result = store_raw(conn, workspace, shop_id, 'statement_transaction', transaction.get('id'), transaction,
        context={k: v for k, v in envelope.items() if k != 'transactions'}, order_id=order, statement_id=statement_id)
    if transaction.get('type') not in KNOWN_TYPES:
        decision(conn, workspace, shop_id, 'UNRECOGNISED_TRANSACTION_TYPE',
            {'transaction_id': transaction.get('id'), 'order_id': order}, {'transaction': transaction, 'statement_id': statement_id})
    links = {transaction[k] for k in ('order_id', 'adjustment_order_id', 'associated_order_id') if transaction.get(k)}
    if len(links) > 1:
        decision(conn, workspace, shop_id, 'AMBIGUOUS_ORDER_LINK', {'transaction_id': transaction.get('id')}, transaction)
    return result


def affiliate_adjustment(row):
    if amount(row.get('revenue_amount')) != 0 or amount(row.get('shipping_cost_amount')) != 0:
        raise ReviewRequired('ADJUSTMENT_HAS_REVENUE_OR_SHIPPING')
    if not zero_tree(row.get('revenue_breakdown', {})) or not zero_tree(row.get('shipping_cost_breakdown', {})):
        raise ReviewRequired('ADJUSTMENT_HAS_OTHER_COMPONENTS')
    breakdown = row.get('fee_tax_breakdown')
    if not isinstance(breakdown, dict) or not isinstance(breakdown.get('fee'), dict):
        raise ReviewRequired('ADJUSTMENT_FEE_DETAILS_MISSING')
    if set(breakdown) - {'fee', 'tax'}:
        raise ReviewRequired('ADJUSTMENT_HAS_UNKNOWN_BREAKDOWN')
    if not zero_tree(breakdown.get('tax', {})):
        raise ReviewRequired('ADJUSTMENT_HAS_TAX')
    nonzero = [name for name, value in breakdown['fee'].items() if amount(value) != 0]
    if not nonzero or any(not name.startswith('affiliate_') for name in nonzero):
        raise ReviewRequired('ADJUSTMENT_NOT_AFFILIATE_ONLY')
    settled, fees = amount(row.get('settlement_amount')), amount(row.get('fee_tax_amount'))
    if settled != fees:
        raise ReviewRequired('ADJUSTMENT_NET_FEE_MISMATCH')
    return settled



def approved_affiliate_pair(group):
    """Statement identity does not determine an affiliate adjustment's nature."""
    if len(group) != 2:
        return False
    try:
        bases = [r for r in group if amount(r.get('revenue_amount')) > 0]
        adjustments = [r for r in group if amount(r.get('revenue_amount')) == 0]
        if len(bases) != 1 or len(adjustments) != 1:
            return False
        affiliate_adjustment(adjustments[0])
        return True
    except ReviewRequired:
        return False



def shipping_offset(breakdown):
    """A discount may cancel freight. Supplemental splits are evidence only."""
    parts = dict(breakdown)
    fee = amount(parts.pop('actual_shipping_fee_amount', None))
    discount = amount(parts.pop('shipping_fee_discount_amount', None))
    split = parts.pop('supplementary_component', {})
    if fee >= 0 or fee + discount != 0 or not zero_tree(parts) or not isinstance(split, dict):
        raise ReviewRequired('SHIPPING_OFFSET_NOT_VERIFIED')
    if not zero_tree(split):
        rest = dict(split)
        if (amount(rest.pop('customer_shipping_fee_offset_amount', None)) != fee
                or amount(rest.pop('platform_shipping_fee_discount_amount', None)) != discount
                or not zero_tree(rest)):
            raise ReviewRequired('SHIPPING_OFFSET_NOT_VERIFIED')


def shipping_adjustment(row):
    if amount(row.get('revenue_amount')) != 0 or amount(row.get('fee_tax_amount')) != 0:
        raise ReviewRequired('SHIPPING_ADJUSTMENT_HAS_OTHER_AMOUNTS')
    if not zero_tree(row.get('revenue_breakdown', {})) or not zero_tree(row.get('fee_tax_breakdown', {})):
        raise ReviewRequired('SHIPPING_ADJUSTMENT_HAS_OTHER_COMPONENTS')
    breakdown = row.get('shipping_cost_breakdown')
    shipping = amount(row.get('shipping_cost_amount'))
    if not isinstance(breakdown, dict) or zero_tree(breakdown):
        raise ReviewRequired('SHIPPING_ADJUSTMENT_DETAILS_MISSING')
    if shipping == 0:
        shipping_offset(breakdown)
    if amount(row.get('settlement_amount')) != shipping:
        raise ReviewRequired('SHIPPING_ADJUSTMENT_NET_MISMATCH')
    return shipping


def is_shipping_adjustment(row):
    try:
        shipping_adjustment(row)
        return True
    except ReviewRequired:
        return False


def approved_shipping_pair(group):
    if len(group) != 2:
        return False
    try:
        for index, base in enumerate(group):
            if (amount(base.get('revenue_amount')) > 0 or single_refund([base])) and is_shipping_adjustment(group[1-index]):
                return True
        return False
    except ReviewRequired:
        return False


def single_refund(group):
    """User-approved: one zero-revenue record with explicit sale/refund detail."""
    if len(group) != 1:
        return False
    row = group[0]
    breakdown = row.get('revenue_breakdown')
    if not isinstance(breakdown, dict):
        return False
    try:
        return (amount(row.get('revenue_amount')) == 0
            and amount(breakdown.get('refund_subtotal_before_discount_amount')) < 0
            and amount(breakdown.get('subtotal_before_discount_amount')) > 0)
    except ReviewRequired:
        return False


def single_expense(group):
    """Approved single zero-revenue expense; do not infer refusal/delivery cause."""
    if len(group) != 1:
        return False
    row = group[0]
    if not isinstance(row.get('revenue_breakdown'), dict):
        return False
    try:
        fee, shipping = amount(row.get('fee_tax_amount')), amount(row.get('shipping_cost_amount'))
        return (amount(row.get('revenue_amount')) == 0 and zero_tree(row['revenue_breakdown'])
            and fee <= 0 and shipping <= 0 and (fee < 0 or shipping < 0))
    except ReviewRequired:
        return False


def approved_zero_base(group):
    return single_refund(group) or single_expense(group)



def explicit_refund_adjustment(group):
    """Approved pair only: one positive base and one explicit negative refund."""
    if len(group) != 2:
        return False
    try:
        bases = [r for r in group if amount(r.get('revenue_amount')) > 0]
        refunds = [r for r in group if amount(r.get('revenue_amount')) < 0]
        if len(bases) != 1 or len(refunds) != 1:
            return False
        base, refund = bases[0], refunds[0]
        breakdown = refund.get('revenue_breakdown')
        if not isinstance(breakdown, dict):
            return False
        return (bool(base.get('statement_id')) and bool(refund.get('statement_id'))
            and base['statement_id'] != refund['statement_id']
            and amount(breakdown.get('refund_subtotal_before_discount_amount')) < 0
            and amount(breakdown.get('subtotal_before_discount_amount')) == 0)
    except ReviewRequired:
        return False



def approved_mixed_adjustments(group):
    """Only the approved one-base + one-affiliate + one-refund combination."""
    if len(group) != 3:
        return False
    try:
        bases = [r for r in group if amount(r.get('revenue_amount')) > 0]
        affiliate = [r for r in group if amount(r.get('revenue_amount')) == 0]
        refunds = [r for r in group if amount(r.get('revenue_amount')) < 0]
        return (len(bases) == len(affiliate) == len(refunds) == 1
            and approved_affiliate_pair([bases[0], affiliate[0]])
            and explicit_refund_adjustment([bases[0], refunds[0]]))
    except ReviewRequired:
        return False


def refund_adjustment(row):
    # Refund revenue, returned fees and return shipping are already in the net.
    revenue, fee, shipping, settled = [amount(row.get(k)) for k in
        ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount', 'settlement_amount')]
    if revenue + fee + shipping != settled:
        raise ReviewRequired('REFUND_AMOUNT_MISMATCH')
    return settled


def no_statement_data(data):
    rows = data.get('sku_transactions')
    return (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)
        and not any(r.get('statement_id') for r in rows))


def read_receipt(conn, workspace, shop_id, order_id, data, archived=None):
    identity = raw.digest([workspace, shop_id, order_id, 'no_statement_id', data])
    receipt = store.get(identity, 'finance_read_receipt', workspace, conn)
    if not receipt:
        receipt = {'id': identity, 'shop_id': shop_id, 'order_id': order_id, 'status': 'deferred',
            'reason': 'NO_STATEMENT_ID', 'created_at': time.time(), 'policy': POLICY, 'sealed_response': raw.seal(data)}
    if archived:
        receipt['sealed_archived_record'] = raw.seal(dict(archived))
    store.put(conn, 'finance_read_receipt', receipt, workspace)


def defer_empty_decision(conn, workspace, shop_id, order_id, data):
    event_id = raw.digest([workspace, shop_id, 'ORDER_FINANCIAL_COUNT_MISMATCH', {'order_id': order_id}, data])
    event = store.get(event_id, 'financial_decision', workspace, conn)
    if event and event['status'] in ('pending', 'approved_pending_recheck'):
        event.update(status='deferred', resolved_at=time.time(), approved_policy=POLICY,
            resolution='用户要求无结算单ID先不更新；实时API复核后保留查询回执')
        store.put(conn, 'financial_decision', event, workspace)


def summarize_group(group, currency, created):
    if not isinstance(currency, str) or len(currency) != 3:
        raise ReviewRequired('MISSING_CURRENCY')
    if not isinstance(created, (int, float)) or created <= 0:
        raise ReviewRequired('MISSING_ORDER_CREATE_TIME')
    for row in group:
        raw.identifier(row.get('statement_id'), 'SKU结算单 ID')
    bases = [r for r in group if amount(r.get('revenue_amount')) > 0]
    adjustments = [r for r in group if amount(r.get('revenue_amount')) == 0]
    if not bases and approved_zero_base(group):
        bases, adjustments = [group[0]], []
    shipping_pair = approved_shipping_pair(group)
    if not bases and shipping_pair:
        bases = [r for r in group if single_refund([r])]
        adjustments = [r for r in group if r is not bases[0]]
    mixed = approved_mixed_adjustments(group)
    if any(amount(r.get('revenue_amount')) < 0 for r in group):
        if not (explicit_refund_adjustment(group) or mixed):
            raise ReviewRequired('NEGATIVE_REVENUE_RECORD')
        adjustments = [r for r in group if amount(r.get('revenue_amount')) <= 0]
    if not bases:
        raise ReviewRequired('NO_REVENUE_BASE_RECORD')
    if len(bases) != 1:
        raise ReviewRequired('MULTIPLE_BASE_RECORDS')
    if len(adjustments) > 1 and not mixed:
        raise ReviewRequired('MULTIPLE_ADJUSTMENT_RECORDS')
    base = bases[0]
    quantity = base.get('quantity')
    if not isinstance(quantity, str) or not quantity.isdigit() or int(quantity) <= 0:
        raise ReviewRequired('INVALID_BASE_QUANTITY')
    revenue, fee, shipping, settled = [amount(base.get(k)) for k in
        ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount', 'settlement_amount')]
    if revenue + fee + shipping != settled:
        raise ReviewRequired('BASE_AMOUNT_MISMATCH')
    details = []
    for adj in adjustments:
        is_refund = amount(adj.get('revenue_amount')) < 0
        is_shipping = shipping_pair and is_shipping_adjustment(adj)
        adjusted = refund_adjustment(adj) if is_refund else shipping_adjustment(adj) if is_shipping else affiliate_adjustment(adj)
        for name in ('product_name', 'sku_name'):
            if base.get(name) != adj.get(name):
                raise ReviewRequired('SKU_METADATA_MISMATCH')
        details.append({'type': 'REFUND_ADJUSTMENT' if is_refund else 'SHIPPING_ADJUSTMENT' if is_shipping else 'AFFILIATE_COMMISSION_ADJUSTMENT',
            'amount': format(adjusted, 'f'), 'statement_id': adj['statement_id']})
    adjusted_total = sum((amount(d['amount']) for d in details), Decimal(0))
    return {'order_create_time': created, 'currency': currency, 'product_name': base.get('product_name'),
        'sku_name': base.get('sku_name'), 'quantity': int(quantity),
        'base_revenue_amount': base['revenue_amount'], 'base_fee_tax_amount': base['fee_tax_amount'],
        'base_shipping_cost_amount': base['shipping_cost_amount'], 'base_settlement_amount': base['settlement_amount'],
        'base_statement_id': base['statement_id'], 'adjustment_amount': format(adjusted_total, 'f') if details else None,
        'adjustment_type': (details[0]['type'] if len(details) == 1 else 'MULTIPLE_ADJUSTMENTS') if details else None,
        'adjustment_statement_id': details[0]['statement_id'] if len(details) == 1 else None,
        'adjustment_details': details,
        'net_settlement_amount': format(settled + adjusted_total, 'f'), 'status': 'ready'}


def store_order_financial(conn, workspace, shop_id, order_id, data, *, summarize=True):
    raise raw.LedgerError('订单财务API整份返回不得写入原始流水表；SKU财务汇总本轮保持不动')
