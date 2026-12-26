"""Approved statement-reference repair; never rewrites a financial transaction.

Use plan_current for new checks. Historical batch entry points use explicit
policy versions. One-off decisions never extend the general policy.
"""
import copy
import json
import time
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from sqlalchemy import select, update
from app import store, order_ledger as raw, finance_capture as finance

POLICY = '2026-12-18-sku-statement-reference-only-v1'
POLICY_KIND = 'sku_statement_policy'
HISTORY_KIND = 'sku_statement_relink_history'
MAX_AGE = 600
DEFINITION = {'id': POLICY, 'enabled': True, 'scope': 'workspace_all_shops',
    'target_table': finance.summaries.name,
    'conditions': ['complete_current_api', 'unique_full_financial_match',
        'only_statement_ids_differ', 'statement_payment_and_fee_fields_unchanged',
        'old_statement_has_no_order_flow', 'new_statement_order_totals_match'],
    'changed_columns': ['base_statement_id', 'adjustment_statement_id', 'adjustment_details'],
    'original_transactions_writable': False, 'evidence_max_age_seconds': MAX_AGE}


class RecheckRequired(raw.LedgerError):
    def __init__(self, code, paths=None):
        self.code, self.paths = code, paths or []
        super().__init__(code)


def normalized(value, field=''):
    if isinstance(value, dict): return {k: normalized(v, k) for k, v in value.items()}
    if isinstance(value, list): return [normalized(v, field) for v in value]
    if (field.endswith('_amount') or field in ('quantity',)) and value is not None:
        if isinstance(value, bool): raise RecheckRequired('INVALID_FINANCIAL_VALUE', [field])
        try:
            number = Decimal(str(value))
            if not number.is_finite(): raise InvalidOperation()
            return {'decimal': str(number.normalize())}
        except (InvalidOperation, ValueError): raise RecheckRequired('INVALID_FINANCIAL_VALUE', [field]) from None
    return value


def different_paths(before, after, prefix=''):
    if isinstance(before, dict) and isinstance(after, dict):
        result = []
        for k in sorted(set(before) | set(after)):
            path = prefix + '.' + k if prefix else k
            if k not in before or k not in after: result.append(path)
            else: result.extend(different_paths(before[k], after[k], path))
        return result
    return [] if before == after else [prefix]


def statement_changes(before, after, old_id, new_id):
    if not isinstance(before, dict) or before.get('id') != old_id:
        raise RecheckRequired('MISSING_HISTORICAL_STATEMENT')
    if not isinstance(after, dict) or after.get('id') != new_id:
        raise RecheckRequired('MISSING_CURRENT_STATEMENT')
    return different_paths(normalized({k:v for k,v in before.items() if k != 'id'}),
                           normalized({k:v for k,v in after.items() if k != 'id'}))


def complete_order(data, order_id):
    if not isinstance(data, dict) or data.get('order_id') != order_id:
        raise RecheckRequired('ORDER_IDENTITY_MISMATCH')
    rows = data.get('sku_transactions')
    if not isinstance(rows, list) or type(data.get('total_count')) is not int or data['total_count'] != len(rows) or data.get('next_page_token'):
        raise RecheckRequired('INCOMPLETE_ORDER_API')
    if not rows: raise RecheckRequired('NO_SKU_FINANCIAL_EVIDENCE')
    for row in rows:
        raw.identifier(row.get('sku_id'), 'SKU ID'); raw.identifier(row.get('statement_id'), '结算单ID')
    return rows


ZERO_PATHS = (
    'fee_tax_breakdown.fee.pfand_deposit_amount',
    'fee_tax_breakdown.fee.pfand_deposit_refund_amount',
    'fee_tax_breakdown.fee.sfp_plus_service_fee_amount',
    'fee_tax_breakdown.fee.small_order_fee_amount',
    'fee_tax_breakdown.tax.icms_tax_amount',
    'fee_tax_breakdown.tax.smart_coupon_fee_tax_amount',
    'fee_tax_breakdown.tax.union_handling_fee',
    'shipping_cost_breakdown.address_correction_fee',
    'shipping_cost_breakdown.peak_season_surcharge',
)

def comparable(row, before=None):
    """Omit only approved new zero leaves for comparison. Keep source intact."""
    result=copy.deepcopy(row)
    for path in ZERO_PATHS:
        *prefix,k=path.split('.')
        a,b=before or {},result
        for name in prefix:
            a=a.get(name,{}) if isinstance(a,dict) else {}
            b=b.get(name,{}) if isinstance(b,dict) else {}
        if isinstance(a,dict) and isinstance(b,dict) and k not in a and b.get(k)=='0':
            del b[k]
    return result


SUPPLEMENT_PATHS = (
    'fee_tax_breakdown.fee.affiliate_commission_amount_before_pit',
    'shipping_cost_breakdown.supplementary_component.customer_shipping_fee_offset_amount',
    'shipping_cost_breakdown.supplementary_component.refunded_customer_shipping_fee_amount',
    'shipping_cost_breakdown.supplementary_component.return_refund_subsidy_amount',
    'supplementary_component.platform_discount_amount',
    'supplementary_component.platform_discount_refund_amount',
)


def compare_basis(row,allow_supplement):
    if not allow_supplement:return row
    result=copy.deepcopy(row)
    for path in SUPPLEMENT_PATHS:
        *parents,leaf=path.split('.')
        node=result
        for name in parents:
            node=node.get(name) if isinstance(node,dict) else None
        if isinstance(node,dict) and leaf in node:
            # Keep presence significant and reject missing/non-financial values.
            finance.amount(node[leaf])
            node[leaf]='0'
    return result


def financial_signature(row,allow_supplement=False):
    row=compare_basis(row,allow_supplement)
    return raw.encoded(normalized({k:v for k,v in row.items() if k != 'statement_id'}))


def reference_mapping(before, after, order_id, *, allow_zero=False, allow_supplement=False):
    previous, current = complete_order(before, order_id), complete_order(after, order_id)
    changes = different_paths(normalized({k:v for k,v in before.items() if k != 'sku_transactions'}),
                              normalized({k:v for k,v in after.items() if k != 'sku_transactions'}))
    if changes: raise RecheckRequired('ORDER_FINANCIAL_FIELDS_CHANGED', changes)
    groups = []
    for rows in (previous, current):
        by_signature = defaultdict(list)
        for row in rows: by_signature[financial_signature(comparable(row) if allow_zero else row,allow_supplement)].append(row)
        groups.append(by_signature)
    old, new = groups
    if set(old) != set(new): raise RecheckRequired('SKU_FINANCIAL_FIELDS_CHANGED')
    result = {}
    for signature, records in old.items():
        if len(records) != 1 or len(new[signature]) != 1:
            raise RecheckRequired('AMBIGUOUS_FINANCIAL_MATCH')
        if allow_zero and financial_signature(records[0],allow_supplement)!=financial_signature(comparable(new[signature][0],records[0]),allow_supplement):
            raise RecheckRequired('SKU_FINANCIAL_FIELDS_CHANGED')
        a, b = records[0]['statement_id'], new[signature][0]['statement_id']
        if a in result and result[a] != b: raise RecheckRequired('AMBIGUOUS_STATEMENT_MAPPING')
        result[a] = b
    # Two old statements collapsing into one is not an ID-only one-to-one change.
    if len(set(result.values())) != len(result): raise RecheckRequired('AMBIGUOUS_STATEMENT_MAPPING')
    return result


def complete_statement(pages, statement_id, now=None):
    if not pages: raise RecheckRequired('MISSING_STATEMENT_FLOW_EVIDENCE')
    rows, ids, expected, currency = [], set(), None, None
    for index, page in enumerate(pages):
        fetched = page.get('fetched_at')
        if type(fetched) not in (int, float) or not 0 <= (time.time() if now is None else now) - fetched <= MAX_AGE:
            raise RecheckRequired('STALE_API_EVIDENCE')
        reply = page.get('response') or {}; data = reply.get('data') or {}
        if reply.get('code') != 0 or not reply.get('request_id') or data.get('id') != statement_id:
            raise RecheckRequired('INVALID_STATEMENT_API')
        count = data.get('total_count'); values = data.get('transactions')
        if type(count) is not int or count < 0: raise RecheckRequired('INCOMPLETE_STATEMENT_API')
        if values is None and count == 0: values = []
        if not isinstance(values, list) or expected not in (None, count): raise RecheckRequired('INCOMPLETE_STATEMENT_API')
        expected = count
        if data.get('currency'):
            if currency not in (None, data['currency']): raise RecheckRequired('STATEMENT_CURRENCY_CHANGED')
            currency = data['currency']
        if bool(data.get('next_page_token')) != (index < len(pages)-1): raise RecheckRequired('INCOMPLETE_STATEMENT_API')
        for row in values:
            identity = raw.identifier(row.get('id'), '平台流水ID')
            if identity in ids: raise RecheckRequired('DUPLICATE_STATEMENT_FLOW')
            ids.add(identity); rows.append(row)
    if len(rows) != expected: raise RecheckRequired('INCOMPLETE_STATEMENT_API')
    return rows, currency


def linked(row, order_id):
    return order_id in {row.get(k) for k in ('order_id','adjustment_order_id','associated_order_id')}


RELINK = '2026-12-20-sku-verified-flows-v2'
FLOW_POLICY = {**DEFINITION, 'id': RELINK, 'conditions': [
    'complete_current_api','unique_full_financial_match','old_statement_has_no_order_flow',
    'same_payment_id_status_and_net','fee_and_shipping_reclassification_only',
    'unchanged_order_flow_details_and_adjustments','new_statement_order_totals_match'],
    'allowed_header_changes':['id','payment_time','fee_amount','shipping_cost_amount','adjustment_amount']}


ZERO_POLICY = {**FLOW_POLICY, 'id':'2026-12-21-sku-order-scoped-v4',
    'flow_scope':'current_order_and_its_linked_adjustments',
    'missing_to_zero_only':list(ZERO_PATHS)}


SUPPLEMENT_POLICY = {**ZERO_POLICY,'id':'2026-12-21-sku-supplement-v5',
    'existing_numeric_supplement_paths':list(SUPPLEMENT_PATHS),
    'conditions':[v for v in ZERO_POLICY['conditions'] if v not in ('unique_full_financial_match','unchanged_order_flow_details_and_adjustments')]
        + ['unique_match_except_approved_supplements','unchanged_actual_commissions_and_totals','unchanged_adjustments']}


ZERO_NET_POLICY = {**SUPPLEMENT_POLICY,'id':'2026-12-21-sku-zero-net-v6',
    'conditions':[v for v in SUPPLEMENT_POLICY['conditions'] if v!='same_payment_id_status_and_net']
        + ['both_statement_nets_zero','order_and_sku_amounts_unchanged'],
    'optional_payment_fields':['payment_id','payment_status','payment_time']}


def check_header(old,new,a,b,*,zero_net=False):
    paths = statement_changes(old,new,a,b)
    required = ('payment_id','payment_status','currency','statement_time','settlement_amount',
                'fee_amount','shipping_cost_amount','adjustment_amount')
    allowed = set(FLOW_POLICY['allowed_header_changes'])
    if zero_net:
        if any(finance.amount(v.get('settlement_amount')) != 0 for v in (old,new)):
            raise RecheckRequired('NONZERO_STATEMENT_NET')
        allowed.update(ZERO_NET_POLICY['optional_payment_fields'])
        required=tuple(k for k in required if k not in ZERO_NET_POLICY['optional_payment_fields'])
    if any(old.get(k) in (None,'') or new.get(k) in (None,'') for k in required):
        raise RecheckRequired('INCOMPLETE_STATEMENT_HEADERS',sorted(set(paths) | {k for k in required if old.get(k) in (None,'') or new.get(k) in (None,'')}))
    blocked = [p for p in paths if p.split('.')[0] not in allowed]
    if blocked: raise RecheckRequired('STATEMENT_FIELDS_CHANGED',blocked)
    def combined(v): return finance.amount(v['fee_amount']) + finance.amount(v['shipping_cost_amount'])
    if combined(old) != combined(new): raise RecheckRequired('FEE_SHIPPING_TOTAL_CHANGED')


def order_flows(rows, oid):
    # Filter each snapshot independently so reassigned adjustments remain a difference.
    return [row for row in rows if linked(row,oid)]


def verify_native(old_rows,new_rows,oid,adjustment_changed,allow_zero=False,allow_supplement=False):
    def index(rows):
        result = {}
        for row in order_flows(rows,oid):
            if row.get('type') == 'ORDER':
                if row.get('order_id') != oid: continue
                key = ('order',oid)
            else:
                if not row.get('adjustment_id') or not row.get('type'):
                    raise RecheckRequired('UNKNOWN_ADJUSTMENT')
                key = ('adjustment',row['adjustment_id'])
            raw.identifier(row.get('id'),'流水ID')
            if key in result: raise RecheckRequired('AMBIGUOUS_NATIVE_FLOW')
            result[key] = {k:v for k,v in row.items() if k!='id'}
        return result
    before,after = index(old_rows),index(new_rows)
    if ('order',oid) not in before or before.keys()!=after.keys():
        raise RecheckRequired('NATIVE_FLOW_IDENTITIES_CHANGED')
    if adjustment_changed and len(before)==1:
        # An aggregate movement needs evidence of an adjustment elsewhere on the bill.
        for rows in (old_rows,new_rows):
            if not any(r.get('type')!='ORDER' and r.get('adjustment_id') and
                       (r.get('adjustment_order_id') or r.get('associated_order_id') or r.get('order_id'))
                       for r in rows):
                raise RecheckRequired('MISSING_ADJUSTMENT_PROOF')
    for key,row in before.items():
        relax=allow_supplement and key[0]=='order'
        current=comparable(after[key],row) if allow_zero else after[key]
        diff=different_paths(normalized(compare_basis(row,relax)),normalized(compare_basis(current,relax)))
        if diff: raise RecheckRequired('NATIVE_FLOW_DETAILS_CHANGED',diff)


def plan(summary, before, after, old_statements, new_statements, flow_pages, *, fetched_at, header_fetched_at, now=None, historical_flows=None, allow_zero=False, allow_supplement=False, zero_net=False):
    now = time.time() if now is None else now
    if any(type(at) not in (int,float) or not 0 <= now-at <= MAX_AGE for at in (fetched_at,header_fetched_at)):
        raise RecheckRequired('STALE_API_EVIDENCE')
    if summary['status'] != 'ready': raise RecheckRequired('SUMMARY_ALREADY_REQUIRES_REVIEW')
    order_id, sku_id = summary['order_id'], summary['sku_id']
    if allow_zero and historical_flows is None:raise RecheckRequired('MISSING_HISTORICAL_FLOWS')
    if zero_net and not allow_supplement: raise RecheckRequired('INVALID_POLICY')
    if allow_supplement and not allow_zero: raise RecheckRequired('INVALID_POLICY')
    mapping = reference_mapping(before, after, order_id, allow_zero=allow_zero,allow_supplement=allow_supplement)
    changed = {a:b for a,b in mapping.items() if a != b}
    if not changed: return None
    for a,b in changed.items():
        paths = statement_changes(old_statements.get(a), new_statements.get(b), a, b)
        if historical_flows is not None:
            check_header(old_statements[a],new_statements[b],a,b,zero_net=zero_net)
        elif paths: raise RecheckRequired('STATEMENT_FIELDS_CHANGED', paths)
        old_rows, _ = complete_statement(flow_pages.get(a), a, now)
        if any(linked(r, order_id) for r in old_rows): raise RecheckRequired('OLD_STATEMENT_STILL_HAS_ORDER')
        current_rows, currency = complete_statement(flow_pages.get(b), b, now)
        if historical_flows is not None:
            verify_native(historical_flows.get(a,[]),current_rows,order_id,
                          any(p.startswith('adjustment_amount') for p in paths),allow_zero=allow_zero,allow_supplement=allow_supplement)
        ordinary = [r for r in current_rows if r.get('type') == 'ORDER' and linked(r, order_id)]
        if not ordinary or currency != after.get('currency'): raise RecheckRequired('NEW_STATEMENT_ORDER_NOT_VERIFIED')
        sku_rows = [r for r in after['sku_transactions'] if r['statement_id'] == b]
        for field in ('revenue_amount','fee_tax_amount','shipping_cost_amount','settlement_amount'):
            if sum((finance.amount(r.get(field)) for r in ordinary),Decimal(0)) != sum((finance.amount(r.get(field)) for r in sku_rows),Decimal(0)):
                raise RecheckRequired('NEW_STATEMENT_AMOUNT_MISMATCH', [field])
    expected = []
    for data in (before, after):
        group = [r for r in data['sku_transactions'] if r['sku_id'] == sku_id]
        if not group: raise RecheckRequired('SKU_MISSING')
        expected.append(finance.summarize_group(group, data.get('currency'), data.get('order_create_time')))
    old_expected, new_expected = expected
    for field, value in old_expected.items():
        if normalized(summary.get(field),field) != normalized(value,field):
            raise RecheckRequired('SUMMARY_HISTORICAL_EVIDENCE_MISMATCH', [field])
    refs = {k:new_expected[k] for k in DEFINITION['changed_columns']}
    if all(summary[k] == v for k,v in refs.items()): return None
    if historical_flows is not None:
        expected_details = [{**d,'statement_id':mapping[d['statement_id']]} for d in summary['adjustment_details'] or []]
        if refs['adjustment_details'] != expected_details:
            raise RecheckRequired('ADJUSTMENT_DETAIL_ORDER_CHANGED')
    return {'policy': ZERO_NET_POLICY['id'] if zero_net else SUPPLEMENT_POLICY['id'] if allow_supplement else ZERO_POLICY['id'] if allow_zero else POLICY if historical_flows is None else RELINK,'key':{k:summary[k] for k in ('workspace','shop_id','order_id','sku_id')},
        'before':copy.deepcopy(dict(summary)), 'references':refs,'mapping':changed,
        'evidence_hash':raw.digest([before,after,old_statements,new_statements,flow_pages,historical_flows]),
        'valid_until':min(fetched_at,header_fetched_at,*[p['fetched_at'] for pages in flow_pages.values() for p in pages])+MAX_AGE}


def plan_current(conn, summary, evidence):
    """Read-only entry for the current workspace. Never auto-enable a policy."""
    old, new = evidence['before_order'], evidence['after_order']
    mapping = reference_mapping(old, new, summary['order_id'],
                                allow_zero=True, allow_supplement=True)
    changed = [(a,b) for a,b in mapping.items() if a != b]
    if not changed:
        return None
    old_headers, new_headers = evidence['old_statements'], evidence['new_statements']
    zero_net = True
    for a,b in changed:
        left, right = old_headers.get(a), new_headers.get(b)
        statement_changes(left, right, a, b)
        if any(finance.amount(v.get('settlement_amount')) != 0 for v in (left,right)):
            zero_net = False
    # Mixed groups retain regular payment checks. Never relax the entire order
    # because one of its statement pairs is zero.
    policy = ZERO_NET_POLICY if zero_net else SUPPLEMENT_POLICY
    workspace = summary['workspace']
    if store.get(policy['id'], POLICY_KIND, workspace, conn) != {**policy, 'workspace':workspace}:
        raise RecheckRequired('POLICY_NOT_LOADED')
    return plan(summary, old, new, old_headers, new_headers, evidence['flow_pages'],
                fetched_at=evidence['fetched_at'], header_fetched_at=evidence['header_fetched_at'],
                historical_flows=evidence['historical_flows'], allow_zero=True,
                allow_supplement=True, zero_net=zero_net)


def authorize_policy(conn, workspace, policy=DEFINITION):
    identity=policy['id']
    definition = {**policy,'workspace':workspace}
    previous = store.get(identity,POLICY_KIND,workspace,conn)
    if previous and previous != definition: raise RecheckRequired('POLICY_DEFINITION_CHANGED')
    if not previous:
        store.put(conn,POLICY_KIND,definition,workspace)
        from app import audit_ledger
        audit_ledger.append(conn,workspace,'sku_statement_policy',identity,{'action':'user_approved','definition_hash':raw.digest(definition)})
    return definition


def apply(conn, proposal, evidence):
    if time.time() > proposal['valid_until']: raise RecheckRequired('STALE_API_EVIDENCE')
    key = proposal['key']; workspace = key['workspace']
    policy=ZERO_NET_POLICY if proposal['policy']==ZERO_NET_POLICY['id'] else SUPPLEMENT_POLICY if proposal['policy']==SUPPLEMENT_POLICY['id'] else ZERO_POLICY if proposal['policy']==ZERO_POLICY['id'] else FLOW_POLICY if proposal['policy']==RELINK else DEFINITION
    if store.get(policy['id'],POLICY_KIND,workspace,conn) != {**policy,'workspace':workspace}:
        raise RecheckRequired('POLICY_NOT_LOADED')
    clause = raw.key_clause(finance.summaries,workspace,key['shop_id'],order_id=key['order_id'],sku_id=key['sku_id'])
    current = conn.execute(select(finance.summaries).where(*clause).with_for_update()).mappings().first()
    if current is None or raw.digest(dict(current)) != raw.digest(proposal['before']):
        raise RecheckRequired('SUMMARY_CHANGED_DURING_RECHECK')
    checked = plan(dict(current), evidence['before_order'], evidence['after_order'],
        evidence['old_statements'], evidence['new_statements'], evidence['flow_pages'],
        fetched_at=evidence['fetched_at'], header_fetched_at=evidence['header_fetched_at'],historical_flows=evidence.get('historical_flows'),allow_zero=policy in (ZERO_POLICY,SUPPLEMENT_POLICY,ZERO_NET_POLICY),allow_supplement=policy in (SUPPLEMENT_POLICY,ZERO_NET_POLICY),zero_net=policy is ZERO_NET_POLICY)
    if checked is None or raw.digest(checked) != raw.digest(proposal):
        raise RecheckRequired('PLAN_OR_EVIDENCE_CHANGED')
    identity = raw.digest([policy['id'],key,current['source_hash'],proposal['references']])
    if store.get(identity,HISTORY_KIND,workspace,conn): raise RecheckRequired('PREVIOUS_APPLICATION_REQUIRES_READBACK')
    after = {**dict(current),**proposal['references'],
        'source_hash':raw.digest([policy['id'],current['source_hash'],proposal['references'],proposal['evidence_hash']]),'calculated_at':time.time()}
    conn.execute(update(finance.summaries).where(*clause).values(**{k:after[k] for k in (*DEFINITION['changed_columns'],'source_hash','calculated_at')}))
    readback = dict(conn.execute(select(finance.summaries).where(*clause)).mappings().one())
    if readback != after: raise RecheckRequired('SKU_READBACK_MISMATCH')
    archive=evidence
    if policy in (ZERO_POLICY,SUPPLEMENT_POLICY,ZERO_NET_POLICY):
        import base64,zlib
        archive={'zlib_base64':base64.b64encode(zlib.compress(raw.encoded(evidence).encode(),1)).decode()}
    store.put(conn,HISTORY_KIND,{'id':identity,'policy':policy['id'],**key,'verified_at':time.time(),
        'sealed':raw.seal({'before':dict(current),'after':after,'evidence':archive}),
        'before_hash':raw.digest(dict(current)),'after_hash':raw.digest(after),'evidence_hash':proposal['evidence_hash']},workspace)
    from app.order_financial_summary import mark_dirty
    mark_dirty(conn,workspace,key['shop_id'],key['order_id'])
    from app import audit_ledger
    audit_ledger.append(conn,workspace,HISTORY_KIND,identity,{'action':'statement_reference_updated',
        'key':key,'before_hash':raw.digest(dict(current)),'after_hash':raw.digest(after),'evidence_hash':proposal['evidence_hash']})
    return identity
