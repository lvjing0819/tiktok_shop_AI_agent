import copy
import json
from datetime import date
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, func
from app import store, order_capture as orders, finance_capture as finance, order_ledger as raw, raw_financial_records as ledger
from app import order_financial_summary as model, analytics, analytics_sources as sources

SHOP = {'id': '10', 'region': 'MY', 'currency': 'MYR', 'timezone': 'Asia/Kuala_Lumpur'}
CREATED = 1793491200  # 2026-11-01 00:00 Kuala Lumpur


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'summary.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY', Fernet.generate_key().decode())


def order(oid='1'):
    return {'id': oid, 'create_time': CREATED, 'status': 'DELIVERED', 'paid_time': CREATED + 60,
        'payment_method_name': 'Cash on delivery', 'is_cod': True,
        'payment': {'currency': 'MYR', 'total_amount': '22', 'seller_discount': '3', 'shipping_fee': '4'},
        'buyer_message': 'not for dashboard', 'recipient_address': {'district_info': [{'address_level': 'L1', 'address_name': 'Selangor'}]},
        'line_items': [{'id': '11', 'sku_id': '101', 'product_id': '1001', 'seller_sku': 'red'},
            {'id': '12', 'sku_id': '101', 'product_id': '1001', 'seller_sku': 'red', 'sub_item_info': [{}, {}]},
            {'id': '13', 'sku_id': '102', 'product_id': '1001', 'seller_sku': 'blue'}]}


def transaction(tid='21', **overrides):
    return {'id': tid, 'order_id': '1', 'type': 'ORDER', 'revenue_amount': '22', 'fee_tax_amount': '-5',
        'shipping_cost_amount': '-2', 'adjustment_amount': '0', 'settlement_amount': '15',
        'revenue_breakdown': {'subtotal_before_discount_amount': '25', 'seller_discount_amount': '-3'},
        'fee_tax_breakdown': {'fee': {'affiliate_commission_amount': '-3', 'affiliate_commission_amount_before_pit': '-3',
            'platform_commission_amount': '-2'}, 'tax': {'sst_amount': '0'}},
        'shipping_cost_breakdown': {'actual_shipping_fee_amount': '-6', 'shipping_fee_discount_amount': '4',
            'supplementary_component': {'platform_shipping_fee_discount_amount': '4'}}, **overrides}


def save_tx(conn, tx, sid='31', currency='MYR'):
    return ledger.insert(conn, 'w', '10', sid, tx,
        {'id': sid, 'currency': currency, 'create_time': CREATED + 100},
        {'id': sid, 'currency': currency})


def seed():
    with store.db(write=True) as c:
        orders.persist(c, 'w', '10', order())
        save_tx(c, transaction())


def rebuild():
    with store.db(write=True) as c: return model.rebuild(c, 'w', SHOP, '1')


def test_actual_fee_columns_and_supplementary_exclusion():
    assert len(model.FIELD_SPEC) == 116
    assert all('supplementary_component' not in v['path'] for v in model.FIELD_SPEC)
    assert 'fee__affiliate_commission_amount_before_pit' in model.summaries.c
    assert len({v['column'] for v in model.FIELD_SPEC}) == 116


def test_one_order_multiple_skus_preserves_counts_payment_and_fees():
    seed(); row = rebuild()
    assert row['item_quantity'] == 4 and row['sku_count'] == 2
    assert {r['sku_id']: r['quantity'] for r in row['sku_items']} == {'101': 3, '102': 1}
    assert raw.unseal(row['payment_details'])['seller_discount'] == '3'
    assert 'buyer_message' not in raw.unseal(row['sealed_order'])
    assert row['payment_method_name'] == 'Cash on delivery'
    assert row['shipping__shipping_fee_discount_amount'] == '4'
    assert row['fee__affiliate_commission_amount_before_pit'] == '-3'
    assert row['fee_tax_amount'] == '-5' and row['net_settlement_amount'] == '15'
    assert row['tax__sst_amount'] == '0' and row['tax__vat_amount'] is None


def test_statement_source_only_and_compensation_not_added_twice():
    seed()
    with store.db(write=True) as c:
        # The order-query copy is not a second monetary transaction.
        with pytest.raises(raw.LedgerError):
            finance.store_raw(c, 'w', '10', 'order_financial', '1', {'settlement_amount': '15',
                'sku_transactions': [{'statement_id': '31'}]}, order_id='1')
        comp = transaction('22', order_id=None, adjustment_order_id='1', adjustment_id='99',
            type='PLATFORM_REIMBURSEMENT', revenue_amount='0', fee_tax_amount='0', shipping_cost_amount='0',
            adjustment_amount='2', settlement_amount='2', fee_tax_breakdown={}, shipping_cost_breakdown={})
        save_tx(c, comp, '32')
    row = rebuild()
    assert row['financial_record_count'] == 2
    assert row['order_settlement_amount'] == '15' and row['net_settlement_amount'] == '17'
    assert row['compensation_amount'] == '2'
    assert row['compensation_details'][0]['adjustment_id'] == '99'
    assert row['compensation_details'][0]['settlement_time'] == CREATED + 100
    assert row['compensation_details'][0]['compensation_time'] is None


def test_zero_net_fee_has_occurrence_evidence_and_missing_stays_unknown():
    seed()
    second = transaction('22', revenue_amount='0', fee_tax_amount='5', shipping_cost_amount='0', settlement_amount='5',
        fee_tax_breakdown={'fee': {'affiliate_commission_amount': '3', 'affiliate_commission_amount_before_pit': '3',
            'platform_commission_amount': '2'}, 'tax': {}})
    with store.db(write=True) as c: save_tx(c, second, '32')
    row = rebuild()
    assert row['fee__affiliate_commission_amount'] == '0'
    assert row['fee_occurrences']['fee__affiliate_commission_amount']['nonzero'] == 2
    assert row['tax__sst_amount'] is None


def test_order_creation_local_date_and_exclusive_boundary(monkeypatch):
    seed(); rebuild()
    with store.db(write=True) as c:
        second = order('2'); second['create_time'] += 86400
        orders.persist(c, 'w', '10', second); model.rebuild(c, 'w', SHOP, '2')
        store.put(c, 'order_summary_cutover', {'id': model.cutover_id('w', '10'), 'shop_id': '10', 'status': 'active', 'policy': model.POLICY}, 'w')
    window = sources.Window(start_date='2026-11-01', end_date='2026-11-01')
    snap = model.snapshot('w', '10', 'orders', window, SHOP['timezone'])
    assert [r['id'] for r in snap['data']['rows']] == ['1']
    assert snap['storage'] == model.TABLE_NAME
    pair = sources.period_sources('w', SHOP, window)
    assert pair['orders'] == snap
    assert pair['finance'] == model.snapshot('w', '10', 'finance', window, SHOP['timezone'])
    monkeypatch.setattr(model, '_snapshot_rows', lambda *args: pytest.fail('materialized coverage'))
    coverage = sources.period_sources('w', SHOP, window, coverage_only=True)
    for source in ('orders', 'finance'):
        assert coverage[source] == {'complete': pair[source]['complete']}


def test_no_finance_is_not_zero_and_finance_before_order_is_deferred():
    with store.db(write=True) as c:
        save_tx(c, transaction())
        assert model.rebuild(c, 'w', SHOP, '1') is None
        orders.persist(c, 'w', '10', order('2'))
        row = model.rebuild(c, 'w', SHOP, '2')
    assert row['net_settlement_amount'] is None and row['finance_status'] == 'not_queried'


def test_unknown_field_and_amount_mismatch_never_overwrite_last_good():
    seed(); good = rebuild()
    with store.db(write=True) as c:
        bad = transaction('22'); bad['fee_tax_breakdown']['fee']['future_fee_amount'] = '-1'
        save_tx(c, bad, '32')
    with pytest.raises(model.SummaryError, match='UNKNOWN_DETAIL_FIELDS'): rebuild()
    with store.db() as c:
        saved = c.execute(select(model.summaries.c.source_version)).scalar_one()
        assert saved == good['source_version']


def test_same_source_does_not_duplicate_rows_and_hash_is_stable():
    seed(); first = rebuild(); second = rebuild()
    assert first['source_version'] == second['source_version']
    with store.db() as c: assert c.execute(select(func.count()).select_from(model.summaries)).scalar_one() == 1


def test_source_update_and_derived_refresh_queue_commit_together():
    seed()
    result = model.refresh_dirty('w', [SHOP])
    assert result['updated'] == 1
    assert not store.list_records('order_summary_dirty', 'w')
    with pytest.raises(RuntimeError):
        with store.db(write=True) as c:
            changed = order(); changed['status'] = 'COMPLETED'
            orders.persist(c, 'w', '10', changed)
            raise RuntimeError('rollback')
    assert not store.list_records('order_summary_dirty', 'w')
    with store.db(write=True) as c:
        changed = order(); changed['status'] = 'COMPLETED'; orders.persist(c, 'w', '10', changed)
    assert len(store.list_records('order_summary_dirty', 'w')) == 1
    model.refresh_dirty('w', [SHOP])
    with store.db() as c: assert c.execute(select(model.summaries.c.order_status)).scalar_one() == 'COMPLETED'


def test_activated_dashboard_and_drilldown_do_not_read_old_tables(monkeypatch):
    seed(); model.refresh_dirty('w', [SHOP])
    with store.db(write=True) as c:
        store.put(c, 'order_summary_cutover', {'id': model.cutover_id('w', '10'), 'shop_id': '10', 'status': 'active', 'policy': model.POLICY}, 'w')
    monkeypatch.setattr(sources, 'shops', lambda w: [SHOP])
    monkeypatch.setattr(raw, 'dashboard_snapshot', lambda *a: pytest.fail('legacy reader'))
    monkeypatch.setattr(sources.cache, 'lookup', lambda *a: pytest.fail('legacy cache'))
    window = sources.Window(start_date='2026-11-01', end_date='2026-11-01')
    report = analytics.period('w', SHOP, window)
    assert report['orders']['total'] == 1
    assert report['finance']['net_settlement'] == '15'
    assert report['finance']['transaction_count'] == 1
    assert report['finance']['statement_count'] == 1
    detail = analytics.drilldown('w', window, '10', 'expense', 'fee.platform_commission_amount')
    assert detail['total'] == 1 and detail['rows'][0]['amount'] == '-2'


def test_cutover_rejects_missing_proofs_without_stopping_old_polls():
    seed(); rebuild()
    store.save({'id': 'old', 'shop_id': '10', 'enabled': True}, 'order_poll', 'w')
    with pytest.raises(model.SummaryError, match='CUTOVER_BLOCKED'): model.activate('w', '10')
    assert store.get('old', 'order_poll', 'w')['enabled']
    assert not model.active('w', '10')


def test_workspace_isolation():
    seed(); rebuild()
    assert model.readiness('other', '10')['summaries'] == 0


def test_invalid_currency_and_top_amount_are_explicit_errors():
    seed()
    with store.db(write=True) as c:
        save_tx(c, transaction('22'), '32', currency='THB')
    with pytest.raises(model.SummaryError, match='MULTIPLE_SETTLEMENT_CURRENCIES'): rebuild()


def test_raw_flows_alone_cannot_claim_verified_sku_coverage_or_cutover():
    seed()
    with store.db(write=True) as c:
        for kind, prefix in [('order_capture', 'order_capture_v1'), ('finance_capture', 'finance_capture_v1')]:
            store.put(c, kind, {'id': sources.key(prefix, 'w', '10'), 'shop_id': '10',
                'status': 'completed', 'finished_at': CREATED + 1000}, 'w')
        for kind in ('order_poll', 'analytics_poll'):
            store.put(c, kind, {'id': 'old-' + kind, 'shop_id': '10', 'enabled': True, 'lease_until': 0}, 'w')
    for source in ('orders', 'finance', 'analytics', 'analytics_api', 'summary_service'):
        model.acknowledge('w', '10', source)
    model.refresh_dirty('w', [SHOP])
    check = model.readiness('w', '10')
    assert not check['ready']
    with pytest.raises(model.SummaryError, match='CUTOVER_BLOCKED'):
        model.activate('w', '10')
    assert not model.active('w', '10')
    for kind in ('order_poll', 'analytics_poll'):
        assert store.get('old-' + kind, kind, 'w')['enabled']


def test_read_api_is_scoped_and_excludes_encrypted_internal_projections(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setenv('APP_TOKEN', '')
    seed(); rebuild(); client = TestClient(app)
    result = client.get('/api/finance-data/order-summaries?shop_id=10', headers={'x-shop-id': 'w'})
    assert result.status_code == 200
    data = result.json(); assert data['total'] == 1
    assert 'sealed_order' not in data['rows'][0] and 'payment_details' not in data['rows'][0]
    assert data['rows'][0]['fee__affiliate_commission_amount_before_pit'] == '-3'
    assert client.get('/api/finance-data/order-summaries?shop_id=10', headers={'x-shop-id': 'other'}).json()['total'] == 0
    fields = client.get('/api/finance-data/order-summary-fields', headers={'x-shop-id': 'w'}).json()['fields']
    assert len(fields) == 116 and all(v['name'] and v['path'] for v in fields)


def test_local_busy_rollback_retry_cannot_duplicate_order_or_queue():
    import sqlite3
    from sqlalchemy.exc import OperationalError
    attempts = []
    def action():
        with store.db(write=True) as c:
            orders.persist(c, 'w', '10', order())
            attempts.append(1)
            if len(attempts) == 1:
                cause = sqlite3.OperationalError('database is locked'); cause.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError('commit', {}, cause)
    model.local_transaction(action)
    assert len(attempts) == 2
    with store.db() as c: assert c.execute(select(func.count()).select_from(orders.headers)).scalar_one() == 1
    assert len(store.list_records('order_summary_dirty', 'w')) == 1


def test_unknown_active_reader_version_does_not_fall_back_to_old_tables(monkeypatch):
    seed(); rebuild()
    store.save({'id': model.cutover_id('w', '10'), 'shop_id': '10', 'status': 'active', 'policy': 'unknown'}, 'order_summary_cutover', 'w')
    monkeypatch.setattr(raw, 'dashboard_snapshot', lambda *a: pytest.fail('legacy fallback'))
    window = sources.Window(start_date='2026-11-01', end_date='2026-11-01')
    with pytest.raises(model.SummaryError, match='READER_POLICY_MISMATCH'):
        sources.snapshot('w', '10', 'orders', window, SHOP['timezone'])


def test_catalog_exposes_original_paths_and_names_can_be_maintained_without_money_changes():
    from app import database_console, field_catalog
    seed(); first = rebuild()
    table = next(v for v in database_console.catalog('w')['tables'] if v['name'] == model.TABLE_NAME)
    assert table['row_count'] == 1 and table['column_count'] == 163
    column = next(v for v in table['columns'] if v['name'] == 'fee__affiliate_commission_amount_before_pit')
    assert column['source_path'] == 'fee_tax_breakdown.fee.affiliate_commission_amount_before_pit'
    assert column['contributory'] is False
    term = next(v for v in field_catalog.listing('w', model.TABLE_NAME)['items'] if v['field'] == column['name'])
    field_catalog.maintain_name('w', model.TABLE_NAME, column['name'], '达人税前佣金说明', term['version'])
    with field_catalog.names_scope('w'):
        assert field_catalog.label(model.TABLE_NAME, column['name']) == '达人税前佣金说明'
    with store.db() as c:
        current = c.execute(select(model.summaries.c.source_version, model.summaries.c.net_settlement_amount)).one()
        assert current == (first['source_version'], '15')


def test_one_unknown_order_cannot_rollback_the_other_orders_in_backfill_batch():
    seed()
    with store.db(write=True) as c:
        bad = transaction('22'); bad['fee_tax_breakdown']['fee']['future_fee_amount'] = '-1'
        save_tx(c, bad, '32')
        orders.persist(c, 'w', '10', order('2'))
    result = model.build('w', SHOP)
    assert result['built'] == 1 and len(result['errors']) == 1
    assert result['errors'][0]['order_id'] == '1'
    with store.db() as c: assert list(c.execute(select(model.summaries.c.order_id)).scalars()) == ['2']
    assert store.list_records('financial_decision', 'w')[0]['status'] == 'pending'


def test_compensation_only_keeps_explicit_zero_fees_without_inventing_sku_settlement(monkeypatch):
    with store.db(write=True) as c:
        orders.persist(c, 'w', '10', order())
        comp = transaction('99', order_id=None, adjustment_order_id='1', adjustment_id='88',
            type='LOGISTICS_REIMBURSEMENT', revenue_amount='0', fee_tax_amount='0', shipping_cost_amount='0',
            adjustment_amount='2', settlement_amount='2',
            fee_tax_breakdown={'fee': {'affiliate_commission_amount': '0', 'affiliate_commission_amount_before_pit': '0',
                'platform_commission_amount': '0'}, 'tax': {'sst_amount': '0'}},
            shipping_cost_breakdown={'actual_shipping_fee_amount': '0', 'shipping_fee_discount_amount': '0'},
            revenue_breakdown={'subtotal_before_discount_amount': '0', 'seller_discount_amount': '0'})
        save_tx(c, comp)
        store.put(c, 'finance_capture', {'id': sources.key('finance_capture_v1', 'w', '10'), 'shop_id': '10',
            'run_id': 'run', 'status': 'completed'}, 'w')
        store.put(c, 'finance_order_job', {'id': sources.key('run', 'order', '1'), 'status': 'deferred'}, 'w')
    row = rebuild()
    assert row['net_settlement_amount'] == '2' and row['compensation_amount'] == '2'
    assert row['fee_tax_amount'] == '0' and row['shipping__shipping_fee_discount_amount'] == '0'
    assert row['fee__affiliate_commission_amount_before_pit'] == '0'
    assert row['order_settlement_amount'] is None and all(not s['finance'] for s in row['sku_items'])
    assert row['finance_status'] == 'complete' and row['amount_check'] == 'adjustment_only'
    model.refresh_dirty('w', [SHOP])
    store.save({'id': model.cutover_id('w', '10'), 'shop_id': '10', 'status': 'active', 'policy': model.POLICY}, 'order_summary_cutover', 'w')
    monkeypatch.setattr(sources, 'shops', lambda w: [SHOP])
    window = sources.Window(start_date='2026-11-01', end_date='2026-11-01')
    report = analytics.period('w', SHOP, window)
    assert report['finance']['net_settlement'] == '2' and report['finance']['fees'] == '0'
    assert report['finance']['positive']['orders'] == 1


def test_cutover_does_not_wait_for_other_shops_or_affiliate_only_jobs():
    def job(shop, source):
        return {'id': 'queued', 'status': 'queued', 'completed': [], 'errors': [],
            'units': [{'shop_id': shop, 'source': source, 'start_date': '2026-11-01', 'end_date': '2026-11-01'}]}
    seed(); rebuild()
    store.save(job('20', 'finance'), 'analytics_job', 'w')
    assert not any(v['code'] == 'LEGACY_ANALYTICS_JOB_PENDING' for v in model.readiness('w', '10')['blockers'])
    store.save(job('10', 'affiliate'), 'analytics_job', 'w')
    assert not any(v['code'] == 'LEGACY_ANALYTICS_JOB_PENDING' for v in model.readiness('w', '10')['blockers'])
    store.save(job('10', 'finance'), 'analytics_job', 'w')
    assert any(v['code'] == 'LEGACY_ANALYTICS_JOB_PENDING' for v in model.readiness('w', '10')['blockers'])


def test_unapproved_reimbursement_with_nonzero_fee_stops_for_review():
    seed(); first = rebuild()
    with store.db(write=True) as c:
        comp = transaction('99', order_id=None, adjustment_order_id='1', adjustment_id='88',
            type='PLATFORM_REIMBURSEMENT', revenue_amount='0', fee_tax_amount='2', shipping_cost_amount='0',
            adjustment_amount='2', settlement_amount='4')
        save_tx(c, comp)
    with pytest.raises(model.SummaryError, match='REIMBURSEMENT_COMPONENTS_REQUIRE_REVIEW'): rebuild()
    with store.db() as c:
        assert c.execute(select(model.summaries.c.source_version)).scalar_one() == first['source_version']


def test_returned_invalid_fee_is_not_silently_treated_as_missing():
    seed(); first = rebuild()
    with store.db(write=True) as c:
        bad = transaction('22'); bad['fee_tax_breakdown']['fee']['platform_commission_amount'] = 'NaN'
        save_tx(c, bad, '32')
    with pytest.raises(model.SummaryError, match='INVALID_DETAIL_AMOUNT'): rebuild()
    with store.db() as c:
        assert c.execute(select(model.summaries.c.source_version)).scalar_one() == first['source_version']


def test_order_center_and_manual_cost_entry_work_without_old_order_snapshot():
    from app import business
    seed(); rebuild()
    store.save({'id': model.cutover_id('w', '10'), 'shop_id': '10', 'status': 'active', 'policy': model.POLICY}, 'order_summary_cutover', 'w')
    with store.db() as c: assert c.execute(select(func.count()).select_from(business.orders)).scalar_one() == 0
    rows = business.dashboard_order_rows('w')
    assert len(rows) == 1 and rows[0]['order_id'] == '1' and rows[0]['source'] == model.TABLE_NAME
    costs = business.FinanceInput(currency='MYR', procurement='1', logistics='1', advertising='0', other='0',
        platform_fee='5', refund='0', settled_net='15', costs_complete=True, expected_revision=0, source_note='人工确认成本')
    result = business.save_finance('w', '10', '1', costs)
    assert result['revision'] == 1 and result['source'] == 'manual'
    assert result['id'] == rows[0]['id']
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(business.orders)).scalar_one() == 0
        assert c.execute(select(func.count()).select_from(business.financials)).scalar_one() == 1


def test_finance_read_model_never_adds_different_order_currencies(monkeypatch):
    seed(); rebuild()
    with store.db(write=True) as c:
        second = order('2'); second['payment']['currency'] = 'THB'
        orders.persist(c, 'w', '10', second)
        save_tx(c, transaction('22', order_id='2'), '32', currency='THB')
        model.rebuild(c, 'w', SHOP, '2')
    store.save({'id': model.cutover_id('w', '10'), 'shop_id': '10', 'status': 'active', 'policy': model.POLICY}, 'order_summary_cutover', 'w')
    monkeypatch.setattr(sources, 'shops', lambda w: [SHOP])
    result = analytics.period('w', SHOP, sources.Window(start_date='2026-11-01', end_date='2026-11-01'))
    assert result['finance']['fees'] == '-5' and result['finance']['net_settlement'] == '15'
    assert result['coverage']['finance']['status'] == 'partial'
    assert '未跨币种相加' in result['finance']['note']


def conflict_state(**overrides):
    before=overrides.pop('evidence_before_status','DELIVERED')
    return {'id':sources.key('order_capture_v1','w','10'),'shop_id':'10','status':'conflict',
        'mode':'incremental','previous_watermark':CREATED+1,'table':orders.headers.name,
        'business_key':{'shop_id':'10','order_id':'1'},'changed_fields':['status'],
        'sealed_conflict':raw.seal({'before':{'status':before},'after':{'status':'COMPLETED'}}),**overrides}


def test_proven_incremental_conflict_uses_confirmed_values_without_approval():
    seed();rebuild();store.save(conflict_state(),'order_capture','w')
    report=model.readiness('w','10')
    assert not any(v['code']=='ORDER_CAPTURE_NOT_COMPLETED' for v in report['blockers'])
    assert report['warnings'][0]['order_id']=='1'
    assert any(v['code']=='FINANCE_CAPTURE_NOT_COMPLETED' for v in report['blockers'])
    store.save({'id':model.cutover_id('w','10'),'status':'active','policy':model.POLICY},'order_summary_cutover','w')
    snap=model.snapshot('w','10','orders',sources.Window(start_date=date(2026,11,1),end_date=date(2026,11,1)),SHOP['timezone'])
    assert snap['data']['rows'][0]['status']=='DELIVERED'
    assert not snap['complete'] and snap['pending_order_reviews'][0]['order_id']=='1'
    assert '最后确认值' in snap['data_warning']
    assert store.get(conflict_state()['id'],'order_capture','w')['status']=='conflict'


@pytest.mark.parametrize('overrides',[
    {'mode':'full'}, {'previous_watermark':None}, {'sealed_conflict':None},
    {'table':'order_pagination'}, {'changed_fields':['line_items.id 集合变化']},
    {'business_key':{'shop_id':'20','order_id':'1'}},
    {'evidence_before_status':'UNPAID'},
])
def test_unproven_order_conflicts_still_block_migration(overrides):
    seed();rebuild();store.save(conflict_state(**overrides),'order_capture','w')
    assert any(v['code']=='ORDER_CAPTURE_NOT_COMPLETED' for v in model.readiness('w','10')['blockers'])


def test_missing_or_inconsistent_confirmed_projection_still_blocks_conflict_exception():
    from sqlalchemy import update
    seed();rebuild();store.save(conflict_state(),'order_capture','w')
    with store.db(write=True) as c:c.execute(update(model.summaries).values(order_status='UNPAID'))
    assert any(v['code']=='ORDER_CAPTURE_NOT_COMPLETED' for v in model.readiness('w','10')['blockers'])


def test_empty_read_survives_run_change_failure_and_recovery():
    with store.db(write=True) as c:
        orders.persist(c,'w','10',order())
        model.remember_query(c,'w','10','1','deferred',100,request_id='r')
        store.put(c,'finance_capture',dict(id=sources.key('finance_capture_v1','w','10'),
            shop_id='10',run_id='next',status='completed'),'w')
    assert rebuild()['finance_status']=='not_returned'
    with store.db(write=True) as c:
        model.remember_query(c,'w','10','1','retry',110)
        model.remember_query(c,'w','10','1','deferred',101)
    assert rebuild()['finance_status']=='query_failed'
    with store.db(write=True) as c:
        model.remember_query(c,'w','10','1','deferred',120)
    value=rebuild()
    assert value['finance_status']=='not_returned' and value['net_settlement_amount'] is None


def test_finishing_requeues_interim_summary_and_scopes_to_shop():
    from app import native_finance_sync as ns
    with store.db(write=True) as c:
        orders.persist(c,'w','10',order())
        save_tx(c,transaction())
        state=dict(id=sources.key('finance_capture_v1','w','10'),shop_id='10',run_id='r',status='running')
        store.put(c,'finance_capture',state,'w')
    assert rebuild()['finance_status']=='observed_partial'
    model.refresh_dirty('w',[SHOP])
    assert not store.list_records('order_summary_dirty','w')
    with store.db(write=True) as c:
        ns.finish_run(c,'w',state,[])
    assert store.get(state['id'],'finance_capture','w')['status']=='completed'
    assert [r['order_id'] for r in store.list_records('order_summary_dirty','w')]==['1']
