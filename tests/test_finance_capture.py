"""Approved SKU calculations, retired-writer guards, and transport checks.

Native ledger persistence/pagination contracts live in test_raw_financial_records.
Order API snapshots must never be reintroduced into the raw transaction table.
"""
import asyncio
import copy
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, func
from app import store, order_ledger as raw, finance_capture as finance, finance_capture_sync as sync



@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'finance.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY', Fernet.generate_key().decode())


def base(sku='101', statement='31', quantity='1'):
    return {'sku_id': sku, 'sku_name': 'red', 'product_name': 'watch', 'statement_id': statement,
        'quantity': quantity, 'revenue_amount': '22', 'fee_tax_amount': '-9.82',
        'shipping_cost_amount': '-0.25', 'settlement_amount': '11.93',
        'fee_tax_breakdown': {'fee': {'affiliate_commission_deposit': '-4.4'}, 'tax': {}},
        'revenue_breakdown': {'subtotal_before_discount_amount': '46', 'seller_discount_amount': '-24'},
        'shipping_cost_breakdown': {'actual_shipping_fee_amount': '-0.25'}}


def adjustment():
    return {'sku_id': '101', 'sku_name': 'red', 'product_name': 'watch', 'statement_id': '32',
        'quantity': '1', 'revenue_amount': '0', 'fee_tax_amount': '1.1',
        'shipping_cost_amount': '0', 'settlement_amount': '1.1',
        'fee_tax_breakdown': {'fee': {'affiliate_commission_amount': '-3.3',
            'affiliate_commission_amount_before_pit': '-3.3', 'affiliate_commission_release': '4.4'}, 'tax': {}},
        'revenue_breakdown': {}, 'shipping_cost_breakdown': {}}


def document(rows=None):
    rows = [base(), adjustment()] if rows is None else rows
    return {'order_id': '1', 'currency': 'MYR', 'order_create_time': 1793605122,
        **{a: str(sum((finance.amount(r[b]) for r in rows), finance.Decimal(0))) for a, b in
           [('revenue_amount', 'revenue_amount'), ('fee_and_tax_amount', 'fee_tax_amount'),
            ('shipping_cost_amount', 'shipping_cost_amount'), ('settlement_amount', 'settlement_amount')]},
        'sku_transactions': rows, 'total_count': len(rows)}


def summaries():
    with store.db() as conn:
        return conn.execute(select(finance.summaries)).mappings().all()


def test_pagination_must_be_complete_and_accepts_verified_empty_terminal_page():
    state = {'page_token': 'last', 'page_count': 2, 'expected': 2, 'page_ids': ['1', '2']}
    rows, checkpoint = sync.page({'total_count': 2}, 'transactions', state)
    assert rows == [] and checkpoint['page_token'] == ''
    with pytest.raises(raw.LedgerError): sync.page({'total_count': 3}, 'transactions', state)
    with pytest.raises(raw.LedgerError): sync.page({'transactions': [{'id': '1'}], 'total_count': 2}, 'transactions', state)


def test_failed_order_api_is_retryable_without_false_completion(monkeypatch):
    async def fail(*args, **kwargs): raise RuntimeError('offline')
    monkeypatch.setattr(sync.source, 'request', fail)
    job = {'id': 'j', 'order_id': '1', 'shop_id': '10', 'status': 'queued'}
    asyncio.run(sync.order_job('w', job))
    assert store.get('j', 'finance_order_job', 'w')['status'] == 'retry'
    assert not summaries()


def test_request_limit_shared_across_all_shops(monkeypatch):
    active = 0
    maximum = 0
    async def api(*args, **kwargs):
        nonlocal active, maximum
        active += 1; maximum = max(maximum, active)
        await asyncio.sleep(0.001)
        active -= 1
        return {'data': {}}
    async def run():
        token = sync.request_gate.set(asyncio.Semaphore(2))
        try: await asyncio.gather(*(sync.call('w', str(i), '/unused', {}) for i in range(12)))
        finally: sync.request_gate.reset(token)
    monkeypatch.setattr(sync.source, 'request', api)
    asyncio.run(run())
    assert maximum == 2


@pytest.mark.parametrize('always_fail', [False, True])
def test_live_read_network_failures_use_trusted_category_and_bounded_retries(monkeypatch, always_fail):
    from app import shop_api as api
    from app.failure_policy import attach
    calls = []
    async def access(*args, **kwargs): return {'access_token': 'test-only'}, 'generation'
    async def request(*args, **kwargs):
        calls.append(1)
        if always_fail or len(calls) < 3:
            raise attach(api.ShopError('TikTok Shop 网络请求失败'), 'NETWORK_UNAVAILABLE')
        return {'code': 0, 'data': {}}
    async def sleep(*args): pass
    monkeypatch.setattr(api, 'config', lambda: {'app_key': 'test', 'app_secret': 'test'})
    monkeypatch.setattr(api, 'access', access)
    monkeypatch.setattr(api, 'connection', lambda w: {'generation': 'generation', 'sealed': 'test-only'})
    monkeypatch.setattr(api, 'unseal', lambda *args: {'shops': [{'id': '10', 'cipher': 'test-only'}]})
    monkeypatch.setattr(api, 'locked', lambda *args: None)
    monkeypatch.setattr(api, 'request_json', request)
    monkeypatch.setattr(sync.source.asyncio, 'sleep', sleep)
    task = sync.source._request_selected('w', '10', '/finance/202501/orders/1/statement_transactions', {})
    if always_fail:
        with pytest.raises(api.ShopError): asyncio.run(task)
    else:
        assert asyncio.run(task)['code'] == 0
    assert len(calls) == 3


def test_pooled_transport_preserves_read_headers_and_validation(monkeypatch):
    import httpx
    from app import shop_api as api
    async def run():
        seen = []
        async def handler(request):
            seen.append(request)
            return httpx.Response(200, json={'code': 0, 'data': {'example': 'kept'}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            token = api.request_client.set(client)
            try:
                result = await api._request_json('https://open-api.tiktokglobalshop.com/finance/202501/orders/1/statement_transactions',
                    params={'sign': 'test-only'}, headers={'x-tts-access-token': 'test-only'})
                assert result['data'] == {'example': 'kept'}
                assert seen[0].headers['x-tts-access-token'] == 'test-only'
                assert not client.is_closed
            finally: api.request_client.reset(token)
        assert api.request_client.get() is None
    asyncio.run(run())


def fail_one_page_commit(monkeypatch):
    from contextlib import contextmanager
    original = store.db
    failed = False
    @contextmanager
    def fault(write=False):
        nonlocal failed
        with original(write=write) as conn:
            yield conn
            if write and not failed:
                failed = True
                raise RuntimeError('simulated pre-commit failure')
    monkeypatch.setattr(store, 'db', fault)


def test_failed_order_discovery_commit_does_not_skip_time_window(monkeypatch):
    async def api(*args, **kwargs): return {'data': {'orders': [{'id': '1', 'create_time': 105}], 'total_count': 1}}
    monkeypatch.setattr(sync.source, 'request', api)
    state = {'id': 'state', 'run_id': 'r', 'shop_id': '10', 'order_cursor': 100, 'to_time': 110, 'order_paging': {}}
    fail_one_page_commit(monkeypatch)
    with pytest.raises(RuntimeError): asyncio.run(sync.discover_orders('w', state, lambda s: None))
    assert state['order_cursor'] == 100
    assert not store.list_records('finance_order_job', 'w')
    asyncio.run(sync.discover_orders('w', state, lambda s: None))
    assert state['order_cursor'] == 110 and state['orders_discovered']


def test_slow_job_does_not_stall_free_worker(monkeypatch):
    rows = [{'id': x, 'status': 'queued'} for x in ['slow', 'fast1', 'fast2']]
    monkeypatch.setattr(sync, 'jobs', lambda *args: rows)
    async def run():
        release = asyncio.Event()
        async def process(w, job):
            if job['id'] == 'slow': await release.wait()
            if job['id'] == 'fast2': release.set()
            job['status'] = 'completed'
        state = {'id': 'state', 'run_id': 'r'}
        assert await asyncio.wait_for(sync.run_jobs('w', state, 'finance_order_job', process, lambda s: None, 2), 1)
        assert state['processed_in_phase'] == 3
    asyncio.run(run())


def test_unexpected_worker_failure_stops_other_requests_before_transport_close(monkeypatch):
    rows = [{'id': x, 'status': 'queued'} for x in ['slow', 'failed']]
    monkeypatch.setattr(sync, 'jobs', lambda *args: rows)
    cancelled = False
    async def run():
        async def process(w, job):
            nonlocal cancelled
            if job['id'] == 'failed':
                await asyncio.sleep(0)
                raise RuntimeError('failed checkpoint')
            try: await asyncio.Future()
            finally: cancelled = True
        with pytest.raises(RuntimeError):
            await sync.run_jobs('w', {'id': 'state', 'run_id': 'r'}, 'finance_order_job', process, lambda s: None, 2)
        assert cancelled
    asyncio.run(run())


def refund_pair():
    original = base()
    original.update(revenue_amount='175.99', fee_tax_amount='-63.3', shipping_cost_amount='0', settlement_amount='112.69')
    original['revenue_breakdown'] = {'subtotal_before_discount_amount': '400', 'seller_discount_amount': '-224.01'}
    refund = base(statement='32')
    refund.update(revenue_amount='-175.99', fee_tax_amount='18.83', shipping_cost_amount='-52', settlement_amount='-209.16')
    refund['revenue_breakdown'] = {'subtotal_before_discount_amount': '0', 'seller_discount_amount': '0',
        'refund_subtotal_before_discount_amount': '-400', 'seller_discount_refund_amount': '224.01'}
    refund['shipping_cost_breakdown'] = {'customer_paid_shipping_fee_amount': '-23', 'return_shipping_fee_amount': '-29'}
    refund['fee_tax_breakdown'] = {'fee': {'platform_commission_amount': '18.83'}, 'tax': {}}
    return [original, refund]


def test_detail_list_schema_migration_preserves_single_amounts_and_is_idempotent(tmp_path):
    from sqlalchemy import create_engine, MetaData
    engine = create_engine('sqlite:///' + str(tmp_path / 'old-shape.sqlite'))
    legacy_meta = MetaData(); legacy = finance.summaries.to_metadata(legacy_meta)
    legacy._columns.remove(legacy.c.adjustment_details)
    legacy_meta.create_all(engine)
    with engine.begin() as c:
        c.execute(legacy.insert().values(workspace='w', shop_id='10', order_id='1', sku_id='101',
            adjustment_amount='1.10', adjustment_type='AFFILIATE_COMMISSION_ADJUSTMENT',
            adjustment_statement_id='31', net_settlement_amount='13.03', status='ready', source_hash='unchanged', calculated_at=1))
    finance.install(engine); finance.install(engine)
    with engine.connect() as c:
        row = c.execute(select(finance.summaries)).mappings().one()
        assert row['net_settlement_amount'] == '13.03' and row['source_hash'] == 'unchanged'
        assert row['adjustment_details'] == [{'type': 'AFFILIATE_COMMISSION_ADJUSTMENT','amount':'1.10','statement_id':'31'}]


def test_mixed_approval_requeues_only_matching_evidence():
    rows = refund_pair(); rows.append(adjustment())
    state = {'id': 's', 'run_id': 'r', 'shop_id': '10', 'status': 'completed_with_reviews', 'phase': 'done'}
    job = {'id': sync.source.key('r', 'order', '1'), 'run_id': 'r', 'shop_id': '10', 'order_id': '1', 'status': 'review'}
    with store.db(write=True) as c:
        event = finance.decision(c, 'w', '10', 'NEGATIVE_REVENUE_RECORD', {'order_id':'1','sku_id':'101'}, {'rows':rows})
        store.put(c, 'finance_order_job', job, 'w')
    assert sync.requeue_approved_refunds('w', state) == 1
    assert store.get(event, 'financial_decision', 'w')['status'] == 'approved_pending_recheck'
    assert not summaries()


def shipping_only():
    row = adjustment()
    row.update(fee_tax_amount='0', shipping_cost_amount='-0.24', settlement_amount='-0.24')
    row['fee_tax_breakdown'] = {'fee': {}, 'tax': {}}
    row['shipping_cost_breakdown'] = {'actual_shipping_fee_amount': '-4.24', 'shipping_fee_discount_amount': '4'}
    return row



def calculate(rows=None, currency='MYR'):
    data = document(rows)
    return finance.summarize_group(data['sku_transactions'], currency, data['order_create_time'])


@pytest.mark.parametrize('same_statement', [False, True])
def test_affiliate_adjustment_changes_money_once_and_preserves_base_quantity(same_statement):
    rows = [base(), adjustment()]
    if same_statement: rows[1]['statement_id'] = rows[0]['statement_id']
    original = copy.deepcopy(rows)
    result = calculate(rows)
    assert rows == original
    assert result['quantity'] == 1 and result['base_settlement_amount'] == '11.93'
    assert result['adjustment_amount'] == '1.1' and result['net_settlement_amount'] == '13.03'
    assert result['adjustment_type'] == 'AFFILIATE_COMMISSION_ADJUSTMENT'
    assert len(result['adjustment_details']) == 1
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(finance.records)).scalar_one() == 0
        assert c.execute(select(func.count()).select_from(finance.summaries)).scalar_one() == 0


def test_each_sku_keeps_its_own_shipping_and_quantity():
    first, second = calculate([base()]), calculate([base('102', quantity='3')])
    assert [first['quantity'], second['quantity']] == [1, 3]
    assert sum(finance.amount(r['base_shipping_cost_amount']) for r in (first, second)) == finance.Decimal('-0.50')


@pytest.mark.parametrize('change,code', [
    ('mixed_fee','ADJUSTMENT_NOT_AFFILIATE_ONLY'), ('tax','ADJUSTMENT_HAS_TAX'),
    ('shipping','ADJUSTMENT_HAS_REVENUE_OR_SHIPPING'), ('net','ADJUSTMENT_NET_FEE_MISMATCH')])
def test_unknown_affiliate_components_require_review(change, code):
    row = adjustment()
    if change == 'mixed_fee': row['fee_tax_breakdown']['fee']['platform_commission_amount'] = '-0.1'
    if change == 'tax': row['fee_tax_breakdown']['tax']['sst_amount'] = '-0.1'
    if change == 'shipping': row['shipping_cost_amount'] = '-0.1'
    if change == 'net': row['settlement_amount'] = '9'
    with pytest.raises(finance.ReviewRequired, match=code): calculate([base(), row])


@pytest.mark.parametrize('rows,code', [
    ([adjustment()],'NO_REVENUE_BASE_RECORD'),
    ([base(),base(statement='33')],'MULTIPLE_BASE_RECORDS'),
    ([base(),adjustment(),adjustment()],'MULTIPLE_ADJUSTMENT_RECORDS')])
def test_ambiguous_groups_cannot_be_calculated(rows, code):
    with pytest.raises(finance.ReviewRequired, match=code): calculate(rows)


@pytest.mark.parametrize('name', ['revenue_amount','fee_tax_amount','shipping_cost_amount','settlement_amount'])
@pytest.mark.parametrize('value', [None, True, 'NaN', 'Infinity'])
def test_invalid_financial_values_cannot_become_zero(name, value):
    row = base(); row[name] = value
    with pytest.raises(raw.LedgerError): calculate([row])


def test_single_zero_revenue_refund_is_base_without_adjustment():
    row = base(); row.update(revenue_amount='0', fee_tax_amount='-0.54', shipping_cost_amount='-9.22', settlement_amount='-9.76')
    row['revenue_breakdown'] = {'subtotal_before_discount_amount':'46','refund_subtotal_before_discount_amount':'-46'}
    result = calculate([row])
    assert result['net_settlement_amount'] == '-9.76' and result['quantity'] == 1
    assert result['adjustment_amount'] is None and result['adjustment_details'] == []


def test_single_zero_revenue_shipping_expense_is_base():
    row = base(); row.update(revenue_amount='0', fee_tax_amount='0', shipping_cost_amount='-29', settlement_amount='-29')
    row['revenue_breakdown'] = {'subtotal_before_discount_amount':'0','refund_subtotal_before_discount_amount':'0'}
    result = calculate([row], 'THB')
    assert result['base_shipping_cost_amount'] == '-29' and result['net_settlement_amount'] == '-29'
    assert result['adjustment_amount'] is None


def test_explicit_refund_counts_net_once():
    result = calculate(refund_pair(), 'THB')
    assert result['base_settlement_amount'] == '112.69' and result['adjustment_amount'] == '-209.16'
    assert result['net_settlement_amount'] == '-96.47' and result['quantity'] == 1
    assert result['adjustment_type'] == 'REFUND_ADJUSTMENT'


@pytest.mark.parametrize('change,code', [('no_detail','NEGATIVE_REVENUE_RECORD'),
    ('negative_only','NEGATIVE_REVENUE_RECORD'), ('third_record','NEGATIVE_REVENUE_RECORD'),
    ('same_statement','NEGATIVE_REVENUE_RECORD'), ('invalid_net','REFUND_AMOUNT_MISMATCH')])
def test_negative_revenue_without_approved_refund_evidence_is_rejected(change, code):
    rows = refund_pair()
    if change == 'no_detail': rows[1]['revenue_breakdown'] = {}
    if change == 'negative_only': rows = [rows[1]]
    if change == 'third_record': rows.extend([adjustment(), adjustment()])
    if change == 'same_statement': rows[1]['statement_id'] = rows[0]['statement_id']
    if change == 'invalid_net': rows[1]['settlement_amount'] = '-1'
    with pytest.raises(finance.ReviewRequired, match=code): calculate(rows)


def test_multiple_approved_adjustments_keep_individual_details():
    result = calculate([*refund_pair(), adjustment()], 'THB')
    assert result['quantity'] == 1 and len(result['adjustment_details']) == 2
    assert result['adjustment_type'] == 'MULTIPLE_ADJUSTMENTS'
    assert finance.amount(result['adjustment_amount']) == finance.Decimal('-208.06')
    assert finance.amount(result['net_settlement_amount']) == finance.Decimal('-95.37')


def test_shipping_adjustment_is_not_affiliate_commission():
    row = base(); row.update(revenue_amount='22.89', fee_tax_amount='-5.12', shipping_cost_amount='0', settlement_amount='17.77')
    result = calculate([row, shipping_only()])
    assert result['adjustment_details'] == [{'type':'SHIPPING_ADJUSTMENT','amount':'-0.24','statement_id':'32'}]
    assert result['net_settlement_amount'] == '17.53' and result['quantity'] == 1


def test_refund_base_and_return_shipping_keep_base_quantity():
    original = base(); original.update(revenue_amount='0', fee_tax_amount='-0.54', shipping_cost_amount='-2.17', settlement_amount='-2.71')
    original['revenue_breakdown'] = {'subtotal_before_discount_amount':'46','refund_subtotal_before_discount_amount':'-46','seller_discount_amount':'-24.11','seller_discount_refund_amount':'24.11'}
    adj = shipping_only(); adj.update(shipping_cost_amount='-4.98', settlement_amount='-4.98')
    adj['shipping_cost_breakdown'] = {'return_shipping_fee_amount':'-4.98'}
    result = calculate([original, adj])
    assert result['base_settlement_amount'] == '-2.71' and result['net_settlement_amount'] == '-7.69'
    assert result['quantity'] == 1


@pytest.mark.parametrize('change', ['fee', 'missing_detail', 'third_adjustment'])
def test_shipping_adjustment_does_not_approve_unknown_structure(change):
    adj = shipping_only(); rows = [base(), adj]
    if change == 'fee': adj.update(fee_tax_amount='-0.1', settlement_amount='-0.34')
    if change == 'missing_detail': adj['shipping_cost_breakdown'] = {}
    if change == 'third_adjustment': rows.append(shipping_only())
    with pytest.raises(raw.LedgerError): calculate(rows)


def test_zero_net_with_offsetting_internal_shipping_keeps_detail():
    adj = shipping_only(); adj.update(shipping_cost_amount='0', settlement_amount='0')
    adj['shipping_cost_breakdown'] = {'actual_shipping_fee_amount':'-23','shipping_fee_discount_amount':'23'}
    result = calculate([base(), adj])
    assert result['quantity'] == 1 and result['net_settlement_amount'] == base()['settlement_amount']
    assert result['adjustment_details'] == [{'type':'SHIPPING_ADJUSTMENT','amount':'0','statement_id':'32'}]
    adj['shipping_cost_breakdown']['supplementary_component'] = {
        'customer_shipping_fee_offset_amount':'-23','platform_shipping_fee_discount_amount':'23'}
    assert calculate([base(), adj]) == result


@pytest.mark.parametrize('bad', [{'shipping_fee_discount_amount':'22'}, {'other':'1'},
    {'supplementary_component':{'customer_shipping_fee_offset_amount':'-24','platform_shipping_fee_discount_amount':'24'}},
    {'actual_shipping_fee_amount':'23','shipping_fee_discount_amount':'-23'}])
def test_zero_shipping_rejects_unmatched_components(bad):
    adj = shipping_only()
    adj.update(shipping_cost_amount='0', settlement_amount='0',
               shipping_cost_breakdown={'actual_shipping_fee_amount':'-23','shipping_fee_discount_amount':'23',**bad})
    with pytest.raises(finance.ReviewRequired):
        calculate([base(), adj])


@pytest.mark.parametrize('source', ['statement','statement_transaction','order_financial'])
def test_retired_mixed_writer_never_reopens_for_old_callers(source):
    with store.db(write=True) as c:
        with pytest.raises(raw.LedgerError, match='旧财务混合原文写入入口已停用'):
            finance.store_raw(c, 'w', '10', source, '31', document())
        assert c.execute(select(func.count()).select_from(finance.records)).scalar_one() == 0


def test_retired_sync_cannot_issue_api_calls_or_modify_sku(monkeypatch):
    async def forbidden(*args, **kwargs): pytest.fail('Retired finance sync made an API request')
    monkeypatch.setattr(sync.source, 'request', forbidden)
    with pytest.raises(raw.LedgerError, match='旧混合财务同步已停用'):
        asyncio.run(sync.sync_shop('w', '10', refresh=True))
    with store.db(write=True) as c:
        with pytest.raises(raw.LedgerError):finance.store_order_financial(c, 'w', '10', '1', document())
    assert not summaries()


def test_read_routes_keep_native_ledger_workspace_isolation():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app import raw_financial_records as ledger
    from app.finance_capture_routes import router
    with store.db(write=True) as c:
        assert ledger.insert(c, 'w', '10', '31',
            {'id':'99','type':'ORDER','order_id':'1','settlement_amount':'11.93'},
            {'id':'31','currency':'MYR'}, {'id':'31','currency':'MYR'}) == 'inserted'
    app = FastAPI(); app.include_router(router(lambda:'another-workspace'))
    for path in ('records','sku-summaries','decisions'):
        response = TestClient(app).get('/api/finance-data/'+path, params={'shop_id':'10'})
        assert response.status_code == 200 and response.json()['total'] == 0


def test_native_projection_no_raw_order_snapshot_or_second_adjustment():
    from app import native_finance_sync as ns,raw_financial_records as ledger
    source=document()
    with store.db(write=True) as c:
        for i,row in enumerate(source['sku_transactions']):
            sid=row['statement_id']
            ledger.insert(c,'w','10',sid,dict(id=str(i+11),type='ORDER',order_id='1',settlement_amount=row['settlement_amount']),
                dict(id=sid,currency='MYR'),dict(id=sid))
        assert ns.save_order(c,'w','10','1',source)=='completed'
        assert ns.save_order(c,'w','10','1',source)=='completed'
        assert c.execute(select(ledger.records.c.id)).all()==[('11',),('12',)]
        assert c.execute(select(finance.summaries.c.quantity)).scalar_one()==1
        assert ns.save_order(c,'w','10','1',dict(source,settlement_amount='99'))=='review'


def test_append_adjustment_preserves_base_and_checks_ledger():
    from app import native_finance_sync as ns, raw_financial_records as ledger
    with store.db(write=True) as c:
        for i, part in enumerate([base(), adjustment()]):
            sid = part['statement_id']
            amounts = {k: part[k] for k in ('revenue_amount', 'fee_tax_amount', 'shipping_cost_amount', 'settlement_amount')}
            ledger.insert(c, 'w', '10', sid, dict(id=str(i+11), type='ORDER', order_id='1', **amounts),
                          dict(id=sid, currency='MYR'), dict(id=sid))
            if not i:
                assert ns.save_order(c, 'w', '10', '1', document([base()])) == 'completed'
        assert ns.save_order(c, 'w', '10', '1', document()) == 'completed'
        assert ns.save_order(c, 'w', '10', '1', document()) == 'completed'
        assert ns.save_order(c, 'w', '10', '1', document([dict(base(), quantity='2'), adjustment()])) == 'review'
        assert c.execute(select(func.count()).where(store.records.c.kind=='sku_adjustment_history')).scalar_one() == 1
    row = summaries()[0]
    assert row['quantity'] == 1 and row['net_settlement_amount'] == '13.03'
