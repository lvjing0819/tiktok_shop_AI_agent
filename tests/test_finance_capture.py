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


def persist(data):
    with store.db(write=True) as conn:
        return finance.store_order_financial(conn, 'w', '10', '1', data)


def summaries():
    with store.db() as conn:
        return conn.execute(select(finance.summaries)).mappings().all()


def test_real_affiliate_adjustment_counts_money_once_not_quantity():
    data = document()
    assert persist(data) == 'inserted'
    assert persist(data) == 'unchanged'
    row = summaries()[0]
    assert row['quantity'] == 1
    assert row['base_settlement_amount'] == '11.93'
    assert row['adjustment_amount'] == '1.1' and row['net_settlement_amount'] == '13.03'
    assert row['adjustment_type'] == 'AFFILIATE_COMMISSION_ADJUSTMENT'
    assert row['base_statement_id'] == '31' and row['adjustment_statement_id'] == '32'
    with store.db() as conn:
        saved = conn.execute(select(finance.records)).mappings().one()
        assert raw.unseal(saved['sealed'])['record'] == data
        assert 'watch' not in saved['sealed']


def test_two_skus_have_own_shipping_without_order_total_duplication():
    data = document([base('101'), base('102', quantity='3')])
    persist(data)
    result = summaries()
    assert len(result) == 2
    assert [r['base_shipping_cost_amount'] for r in result] == ['-0.25', '-0.25']
    assert sum(finance.amount(r['base_shipping_cost_amount']) for r in result) == finance.Decimal('-0.50')


@pytest.mark.parametrize('change,code', [
    ('mixed_fee', 'ADJUSTMENT_NOT_AFFILIATE_ONLY'), ('tax', 'ADJUSTMENT_HAS_TAX'),
    ('shipping', 'ADJUSTMENT_HAS_REVENUE_OR_SHIPPING'), ('net', 'ADJUSTMENT_NET_FEE_MISMATCH')])
def test_unknown_adjustment_does_not_create_fake_summary(change, code):
    adj = adjustment()
    if change == 'mixed_fee': adj['fee_tax_breakdown']['fee']['platform_commission_amount'] = '-0.1'
    if change == 'tax': adj['fee_tax_breakdown']['tax']['sst_amount'] = '-0.1'
    if change == 'shipping': adj['shipping_cost_amount'] = '-0.1'
    if change == 'net': adj['settlement_amount'] = '9'
    assert persist(document([base(), adj])) == 'review'
    assert not summaries()
    decisions = store.list_records('financial_decision', 'w')
    assert decisions[0]['code'] == code
    assert raw.unseal(decisions[0]['sealed_evidence'])['rows'][1] == adj


@pytest.mark.parametrize('rows,code', [([adjustment()], 'NO_REVENUE_BASE_RECORD'),
    ([base(), base(statement='33')], 'MULTIPLE_BASE_RECORDS'),
    ([base(), adjustment(), adjustment()], 'MULTIPLE_ADJUSTMENT_RECORDS')])
def test_ambiguous_groups_require_user_decision(rows, code):
    persist(document(rows))
    assert not summaries()
    assert store.list_records('financial_decision', 'w')[0]['code'] == code


def test_one_bad_group_does_not_block_other_skus():
    persist(document([base('102'), adjustment()]))
    assert len(summaries()) == 1 and summaries()[0]['sku_id'] == '102'
    assert len(store.list_records('financial_decision', 'w')) == 1


def test_changed_raw_finance_is_never_overwritten_and_existing_summary_marked_review():
    first = document([base()]); persist(first)
    changed = copy.deepcopy(first); changed['sku_transactions'][0]['sku_name'] = 'different'
    assert persist(changed) == 'review'
    assert persist(changed) == 'review'
    assert len(store.list_records('financial_decision', 'w')) == 1
    with store.db() as c:
        saved = c.execute(select(finance.records.c.sealed)).scalar_one()
        assert raw.unseal(saved)['record'] == first
    assert summaries()[0]['status'] == 'review'


def test_empty_result_kept_without_currency_or_fabricated_zero_summary():
    data = {'order_id': '1', 'order_create_time': 0, 'revenue_amount': '0', 'fee_and_tax_amount': '0',
        'shipping_cost_amount': '0', 'settlement_amount': '0', 'sku_transactions': [], 'total_count': 0}
    assert persist(data) == 'deferred'
    assert not summaries() and not store.list_records('financial_decision', 'w')
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(finance.records)).scalar() == 0
    assert raw.unseal(store.list_records('finance_read_receipt', 'w')[0]['sealed_response']) == data


def test_ledger_and_order_source_ids_are_separate_and_compensation_not_allocated():
    with store.db(write=True) as c:
        finance.store_flow(c, 'w', '10', '31', {'id': '1', 'type': 'PLATFORM_REIMBURSEMENT',
            'adjustment_id': '8', 'adjustment_order_id': '1', 'settlement_amount': '8.7'}, {'id': '31', 'currency': 'MYR'})
        finance.store_order_financial(c, 'w', '10', '1', document([base()]))
    assert summaries()[0]['net_settlement_amount'] == '11.93'
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(finance.records)).scalar() == 2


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


def test_read_routes_do_not_leak_other_workspace():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.finance_capture_routes import router
    persist(document())
    app = FastAPI(); app.include_router(router(lambda: 'another-workspace'))
    client = TestClient(app)
    for path in ('records', 'sku-summaries', 'decisions'):
        response = client.get('/api/finance-data/' + path, params={'shop_id': '10'})
        assert response.status_code == 200 and response.json()['total'] == 0


def test_complete_sync_checkpoints_and_resumes_without_repeat_calls(monkeypatch):
    from app import order_capture
    calls = []
    data = document(); data['order_create_time'] = 105
    with store.db(write=True) as c:
        order_capture.persist(c, 'w', '10', {'id': '1', 'create_time': 105, 'line_items': [{'id': '11', 'sku_id': '101'}]})
        order_capture.persist(c, 'w', '10', {'id': '999', 'create_time': 105, 'line_items': [{'id': '9991', 'sku_id': '101'}]})
    async def api(w, shop, path, query, body=None):
        calls.append((path, query))
        if path == '/finance/202309/statements':
            rows = [{'id': '31', 'statement_time': 110, 'currency': 'MYR'}] if query['statement_time_ge'] <= 110 < query['statement_time_lt'] else []
            return {'data': {'statements': rows}}
        if '/statements/31/' in path:
            return {'data': {'id': '31', 'currency': 'MYR', 'create_time': 110, 'total_count': 1,
                'transactions': [{'id': '2', 'order_id': '1', 'type': 'ORDER', 'settlement_amount': '11.93'}]}}
        if path == '/order/202309/orders/search':
            return {'data': {'orders': [{'id': '1', 'create_time': 105}], 'total_count': 1}}
        return {'data': data, 'request_id': 'test-request'}
    monkeypatch.setattr(sync.source, 'request', api)
    monkeypatch.setattr(sync, 'FLOOR', 100)
    monkeypatch.setattr(sync, 'WINDOW', 10)
    monkeypatch.setattr(sync.time, 'time', lambda: 120)
    result = asyncio.run(sync.sync_shop('w', '10'))
    assert result['status'] == 'completed' and result['order_count'] == 1
    assert {j['order_id'] for j in sync.jobs('w', 'finance_order_job', result['run_id'])} == {'1'}
    assert [q['statement_time_ge'] for p, q in calls if p == '/finance/202309/statements'] == [100, 110]
    assert summaries()[0]['net_settlement_amount'] == '13.03'
    count = len(calls)
    assert asyncio.run(sync.sync_shop('w', '10'))['status'] == 'completed'
    assert len(calls) == count
    refreshed = asyncio.run(sync.sync_shop('w', '10', refresh=True))
    assert refreshed['status'] == 'completed' and refreshed['run_id'] != result['run_id']
    assert len(calls) > count


def test_user_approved_single_refund_is_base_and_keeps_negative_shipping():
    row = base()
    row.update(revenue_amount='0', fee_tax_amount='-0.54', shipping_cost_amount='-9.22', settlement_amount='-9.76')
    row['revenue_breakdown'] = {'subtotal_before_discount_amount': '46',
        'refund_subtotal_before_discount_amount': '-46', 'seller_discount_amount': '-24', 'seller_discount_refund_amount': '24'}
    assert persist(document([row])) == 'inserted'
    s = summaries()[0]
    assert s['base_settlement_amount'] == '-9.76' and s['net_settlement_amount'] == '-9.76'
    assert s['quantity'] == 1 and s['adjustment_amount'] is None and s['adjustment_type'] is None
    assert not store.list_records('financial_decision', 'w')


def test_approved_refund_reopens_only_eligible_review_and_resolves_after_fresh_api(monkeypatch):
    row = base()
    row.update(revenue_amount='0', fee_tax_amount='-0.54', shipping_cost_amount='-9.22', settlement_amount='-9.76')
    row['revenue_breakdown'] = {'subtotal_before_discount_amount': '46', 'refund_subtotal_before_discount_amount': '-46'}
    data = document([row]); state = {'id': 's', 'run_id': 'r', 'shop_id': '10', 'status': 'completed_with_reviews', 'phase': 'done'}
    job = {'id': sync.source.key('r', 'order', '1'), 'run_id': 'r', 'shop_id': '10', 'order_id': '1', 'status': 'review'}
    with store.db(write=True) as c:
        event = finance.decision(c, 'w', '10', 'NO_REVENUE_BASE_RECORD', {'order_id': '1', 'sku_id': '101'}, {'rows': [row]})
        store.put(c, 'finance_order_job', job, 'w')
    assert sync.requeue_approved_refunds('w', state) == 1
    assert store.get(event, 'financial_decision', 'w')['status'] == 'approved_pending_recheck'
    assert not summaries()
    async def api(*args, **kwargs): return {'data': data, 'request_id': 'fresh-after-approval'}
    monkeypatch.setattr(sync.source, 'request', api)
    asyncio.run(sync.order_job('w', store.get(job['id'], 'finance_order_job', 'w')))
    assert store.get(event, 'financial_decision', 'w')['status'] == 'resolved'
    assert store.get(job['id'], 'finance_order_job', 'w')['request_id'] == 'fresh-after-approval'
    assert summaries()[0]['net_settlement_amount'] == '-9.76'


def test_approved_single_expense_preserves_fee_without_claiming_refusal():
    row = base()
    row.update(revenue_amount='0', fee_tax_amount='0', shipping_cost_amount='-29', settlement_amount='-29')
    row['revenue_breakdown'] = {'subtotal_before_discount_amount': '0', 'refund_subtotal_before_discount_amount': '0'}
    assert persist(document([row])) == 'inserted'
    s = summaries()[0]
    assert s['base_shipping_cost_amount'] == '-29' and s['net_settlement_amount'] == '-29'
    assert s['adjustment_type'] is None and s['adjustment_amount'] is None
    assert not store.list_records('financial_decision', 'w')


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


def test_failed_flow_commit_cannot_advance_retry_cursor(monkeypatch):
    async def api(*args, **kwargs):
        return {'data': {'id': '31', 'total_count': 1, 'transactions': [{'id': '21', 'order_id': '1', 'type': 'ORDER'}]}}
    monkeypatch.setattr(sync.source, 'request', api)
    job = {'id': 'job', 'run_id': 'r', 'shop_id': '10', 'statement_id': '31', 'page_token': '', 'page_count': 0}
    fail_one_page_commit(monkeypatch)
    asyncio.run(sync.flow_job('w', job))
    saved = store.get('job', 'finance_statement_job', 'w')
    assert saved['status'] == 'retry' and saved['page_count'] == 0 and saved['page_token'] == ''
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(finance.records)).scalar() == 0
    asyncio.run(sync.flow_job('w', saved))
    assert store.get('job', 'finance_statement_job', 'w')['status'] == 'completed'


def test_failed_statement_discovery_commit_does_not_skip_time_window(monkeypatch):
    async def api(*args, **kwargs):
        return {'data': {'statements': [{'id': '31', 'statement_time': 105}], 'total_count': 1}}
    monkeypatch.setattr(sync.source, 'request', api)
    state = {'id': 'state', 'run_id': 'r', 'shop_id': '10', 'cursor': 100, 'to_time': 110, 'statements_seen': 0}
    fail_one_page_commit(monkeypatch)
    with pytest.raises(RuntimeError): asyncio.run(sync.discover('w', state, lambda s: None))
    assert state['cursor'] == 100 and state['statements_seen'] == 0
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(finance.records)).scalar() == 0
    asyncio.run(sync.discover('w', state, lambda s: None))
    assert state['cursor'] == 110 and state['statements_seen'] == 1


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


def test_missing_count_empty_reply_is_deferred_without_inventing_fields():
    empty = {'order_id': '1', 'order_create_time': 0, 'fee_and_tax_amount': '0', 'revenue_amount': '0',
        'shipping_cost_amount': '0', 'settlement_amount': '0', 'sku_transactions': []}
    assert persist(empty) == 'deferred'
    assert persist(empty) == 'deferred'
    receipts = store.list_records('finance_read_receipt', 'w')
    assert len(receipts) == 1 and raw.unseal(receipts[0]['sealed_response']) == empty
    assert not summaries() and not store.list_records('financial_decision', 'w')


def test_empty_reply_does_not_overwrite_an_existing_settlement():
    settled = document([base()]); persist(settled)
    assert persist({'order_id': '1', 'sku_transactions': []}) == 'deferred'
    assert summaries()[0]['net_settlement_amount'] == '11.93'
    with store.db() as c:
        assert raw.unseal(c.execute(select(finance.records.c.sealed)).scalar_one())['record'] == settled


def test_prior_empty_snapshot_archived_only_after_live_reread_before_first_settlement():
    empty = {'order_id': '1', 'sku_transactions': []}
    with store.db(write=True) as c:
        finance.store_raw(c, 'w', '10', 'order_financial', '1', empty, order_id='1')
        finance.decision(c, 'w', '10', 'ORDER_FINANCIAL_COUNT_MISMATCH', {'order_id': '1'}, empty)
    assert persist(document([base()])) == 'inserted'
    receipt = store.list_records('finance_read_receipt', 'w')[0]
    assert raw.unseal(receipt['sealed_response']) == empty
    archived = raw.unseal(receipt['sealed_archived_record'])
    assert raw.unseal(archived['sealed'])['record'] == empty
    assert store.list_records('financial_decision', 'w')[0]['status'] == 'deferred'
    assert summaries()[0]['net_settlement_amount'] == '11.93'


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


def test_approved_explicit_refund_adjustment_preserves_raw_and_counts_net_once():
    data = document(refund_pair()); data['currency'] = 'THB'
    assert persist(data) == 'inserted'
    row = summaries()[0]
    assert row['quantity'] == 1 and row['base_settlement_amount'] == '112.69'
    assert row['base_revenue_amount'] == '175.99' and row['base_shipping_cost_amount'] == '0'
    assert row['adjustment_type'] == 'REFUND_ADJUSTMENT' and row['adjustment_amount'] == '-209.16'
    assert row['net_settlement_amount'] == '-96.47' and row['adjustment_statement_id'] == '32'
    with store.db() as c:
        assert raw.unseal(c.execute(select(finance.records.c.sealed)).scalar_one())['record'] == data


@pytest.mark.parametrize('change,code', [('no_detail', 'NEGATIVE_REVENUE_RECORD'),
    ('negative_only', 'NEGATIVE_REVENUE_RECORD'), ('third_record', 'NEGATIVE_REVENUE_RECORD'),
    ('same_statement', 'NEGATIVE_REVENUE_RECORD'), ('invalid_net', 'REFUND_AMOUNT_MISMATCH')])
def test_refund_approval_does_not_allow_other_negative_patterns(change, code):
    rows = refund_pair()
    if change == 'no_detail': rows[1]['revenue_breakdown'] = {}
    if change == 'negative_only': rows = [rows[1]]
    if change == 'third_record': rows.extend([adjustment(), adjustment()])
    if change == 'same_statement': rows[1]['statement_id'] = rows[0]['statement_id']
    if change == 'invalid_net': rows[1]['settlement_amount'] = '-1'
    assert persist(document(rows)) == 'review'
    assert not summaries()
    assert store.list_records('financial_decision', 'w')[0]['code'] == code


def test_approved_negative_review_requires_fresh_api_before_resolving(monkeypatch):
    rows = refund_pair(); data = document(rows)
    state = {'id': 's', 'run_id': 'r', 'shop_id': '10', 'status': 'completed_with_reviews', 'phase': 'done'}
    job = {'id': sync.source.key('r', 'order', '1'), 'run_id': 'r', 'shop_id': '10', 'order_id': '1', 'status': 'review'}
    with store.db(write=True) as c:
        finance.store_raw(c, 'w', '10', 'order_financial', '1', data, order_id='1')
        event = finance.decision(c, 'w', '10', 'NEGATIVE_REVENUE_RECORD', {'order_id': '1', 'sku_id': '101'}, {'rows': rows})
        store.put(c, 'finance_order_job', job, 'w')
    assert sync.requeue_approved_refunds('w', state) == 1
    assert not summaries()
    assert store.get(event, 'financial_decision', 'w')['status'] == 'approved_pending_recheck'
    async def api(*args, **kwargs): return {'data': data, 'request_id': 'live-refund-recheck'}
    monkeypatch.setattr(sync.source, 'request', api)
    asyncio.run(sync.order_job('w', store.get(job['id'], 'finance_order_job', 'w')))
    assert store.get(event, 'financial_decision', 'w')['status'] == 'resolved'
    assert store.get(job['id'], 'finance_order_job', 'w')['request_id'] == 'live-refund-recheck'
    assert summaries()[0]['net_settlement_amount'] == '-96.47'


def test_same_statement_affiliate_adjustment_uses_same_approved_amount_rule():
    original = base(); original.update(revenue_amount='22.89', fee_tax_amount='-10.55',
        shipping_cost_amount='-0.75', settlement_amount='11.59')
    adj = adjustment(); adj.update(statement_id='31', fee_tax_amount='0.84', settlement_amount='0.84')
    adj['fee_tax_breakdown']['fee'] = {'affiliate_commission_amount': '-2.51',
        'affiliate_commission_amount_before_pit': '-2.51', 'affiliate_commission_release': '3.35'}
    assert persist(document([original, adj])) == 'inserted'
    row = summaries()[0]
    assert row['quantity'] == 1 and row['adjustment_amount'] == '0.84' and row['net_settlement_amount'] == '12.43'
    assert row['base_statement_id'] == row['adjustment_statement_id'] == '31'
    assert row['adjustment_type'] == 'AFFILIATE_COMMISSION_ADJUSTMENT'


def test_same_statement_does_not_allow_mixed_adjustment_fees():
    adj = adjustment(); adj['statement_id'] = '31'
    adj['fee_tax_breakdown']['fee']['transaction_fee_amount'] = '-0.1'
    assert persist(document([base(), adj])) == 'review'
    assert not summaries()
    assert store.list_records('financial_decision', 'w')[0]['code'] == 'ADJUSTMENT_NOT_AFFILIATE_ONLY'


def test_same_statement_approved_review_requires_new_api_read(monkeypatch):
    adj = adjustment(); adj['statement_id'] = '31'
    rows = [base(), adj]; data = document(rows)
    state = {'id': 's', 'run_id': 'r', 'shop_id': '10', 'status': 'completed_with_reviews', 'phase': 'done'}
    job = {'id': sync.source.key('r', 'order', '1'), 'run_id': 'r', 'shop_id': '10', 'order_id': '1', 'status': 'review'}
    with store.db(write=True) as c:
        finance.store_raw(c, 'w', '10', 'order_financial', '1', data, order_id='1')
        event = finance.decision(c, 'w', '10', 'SAME_STATEMENT_ADJUSTMENT', {'order_id': '1', 'sku_id': '101'}, {'rows': rows})
        store.put(c, 'finance_order_job', job, 'w')
    assert sync.requeue_approved_refunds('w', state) == 1
    assert not summaries()
    assert store.get(event, 'financial_decision', 'w')['status'] == 'approved_pending_recheck'
    async def api(*args, **kwargs): return {'data': data, 'request_id': 'live-same-statement-recheck'}
    monkeypatch.setattr(sync.source, 'request', api)
    asyncio.run(sync.order_job('w', store.get(job['id'], 'finance_order_job', 'w')))
    assert store.get(event, 'financial_decision', 'w')['status'] == 'resolved'
    assert store.get(job['id'], 'finance_order_job', 'w')['request_id'] == 'live-same-statement-recheck'
    assert summaries()[0]['net_settlement_amount'] == '13.03'


def test_approved_mixed_affiliate_and_refund_keeps_two_details_in_one_row():
    original, refund = refund_pair()
    original.update(revenue_amount='21.89', fee_tax_amount='-10.88', shipping_cost_amount='-0.71', settlement_amount='10.3')
    refund.update(revenue_amount='-21.89', fee_tax_amount='6.36', shipping_cost_amount='-9.78', settlement_amount='-25.31')
    affiliate = adjustment(); affiliate.update(statement_id='31', fee_tax_amount='0.99', settlement_amount='0.99')
    data = document([original, affiliate, refund])
    assert persist(data) == 'inserted'
    row = summaries()[0]
    assert row['quantity'] == 1 and row['base_settlement_amount'] == '10.3'
    assert row['adjustment_amount'] == '-24.32' and row['net_settlement_amount'] == '-14.02'
    assert row['adjustment_type'] == 'MULTIPLE_ADJUSTMENTS' and row['adjustment_statement_id'] is None
    assert row['adjustment_details'] == [
        {'type': 'AFFILIATE_COMMISSION_ADJUSTMENT', 'amount': '0.99', 'statement_id': '31'},
        {'type': 'REFUND_ADJUSTMENT', 'amount': '-25.31', 'statement_id': '32'}]
    with store.db() as c:
        assert raw.unseal(c.execute(select(finance.records.c.sealed)).scalar_one())['record'] == data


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


def test_shipping_only_adjustment_kept_separate_from_affiliate():
    original = base(); original.update(revenue_amount='22.89', fee_tax_amount='-5.12',
        shipping_cost_amount='0', settlement_amount='17.77')
    assert persist(document([original, shipping_only()])) == 'inserted'
    row = summaries()[0]
    assert row['quantity'] == 1 and row['adjustment_amount'] == '-0.24' and row['net_settlement_amount'] == '17.53'
    assert row['adjustment_details'] == [{'type':'SHIPPING_ADJUSTMENT','amount':'-0.24','statement_id':'32'}]


def test_zero_refund_base_plus_return_shipping_is_approved():
    original = base(); original.update(revenue_amount='0', fee_tax_amount='-0.54',
        shipping_cost_amount='-2.17', settlement_amount='-2.71')
    original['revenue_breakdown'] = {'subtotal_before_discount_amount':'46','refund_subtotal_before_discount_amount':'-46',
        'seller_discount_amount':'-24.11','seller_discount_refund_amount':'24.11'}
    shipping = shipping_only(); shipping.update(shipping_cost_amount='-4.98', settlement_amount='-4.98')
    shipping['shipping_cost_breakdown'] = {'return_shipping_fee_amount':'-4.98'}
    assert persist(document([original, shipping])) == 'inserted'
    row = summaries()[0]
    assert row['base_settlement_amount'] == '-2.71' and row['adjustment_amount'] == '-4.98'
    assert row['net_settlement_amount'] == '-7.69' and row['quantity'] == 1
    assert not store.list_records('financial_decision','w')


@pytest.mark.parametrize('change', ['fee', 'missing_detail', 'third_adjustment'])
def test_shipping_approval_does_not_allow_unknown_mixed_structures(change):
    shipping = shipping_only(); rows = [base(), shipping]
    if change == 'fee': shipping['fee_tax_breakdown']['fee']['platform_commission_amount'] = '1'
    if change == 'missing_detail': shipping['shipping_cost_breakdown'] = {}
    if change == 'third_adjustment': rows.append(adjustment())
    assert persist(document(rows)) == 'review'
    assert not summaries()


def test_shipping_review_requires_live_requery(monkeypatch):
    rows = [base(), shipping_only()]
    state = {'id':'s','run_id':'r','shop_id':'10','status':'completed_with_reviews','phase':'done'}
    job = {'id':sync.source.key('r','order','1'),'run_id':'r','shop_id':'10','order_id':'1','status':'review'}
    with store.db(write=True) as c:
        finance.store_raw(c,'w','10','order_financial','1',document(rows),order_id='1')
        event = finance.decision(c,'w','10','ADJUSTMENT_HAS_REVENUE_OR_SHIPPING',{'order_id':'1','sku_id':'101'},{'rows':rows})
        store.put(c,'finance_order_job',job,'w')
    assert sync.requeue_approved_refunds('w',state) == 1
    assert not summaries()
    async def api(*args, **kwargs): return {'data':document(rows),'request_id':'live-shipping-recheck'}
    monkeypatch.setattr(sync.source,'request',api)
    asyncio.run(sync.order_job('w',store.get(job['id'],'finance_order_job','w')))
    assert store.get(event,'financial_decision','w')['status'] == 'resolved'
    assert summaries()[0]['adjustment_type'] == 'SHIPPING_ADJUSTMENT'


def test_raw_only_keeps_full_native_data_without_generating_sku_summary():
    data = document([adjustment()])  # SKU classification needs approval, raw capture does not derive it.
    with store.db(write=True) as conn:
        assert finance.store_order_financial(conn,'w','10','1',data,summarize=False)=='inserted'
    assert not summaries() and not store.list_records('financial_decision','w')
    with store.db() as conn:
        saved=conn.execute(select(finance.records.c.sealed)).scalar_one()
        assert raw.unseal(saved)['record']==data


def test_raw_only_retains_count_checks_and_changed_content_protection():
    data=document(); persist(data)
    with store.db(write=True) as conn:
        assert finance.store_order_financial(conn,'w','10','1',data,summarize=False)=='unchanged'
    before=dict(summaries()[0])
    assert before['status']=='ready'
    changed=copy.deepcopy(data); changed['sku_transactions'][0]['sku_name']='different'
    with store.db(write=True) as conn:
        assert finance.store_order_financial(conn,'w','10','1',changed,summarize=False)=='review'
    assert summaries()[0]['status']=='review' and summaries()[0]['net_settlement_amount']==before['net_settlement_amount']
    assert store.list_records('financial_decision','w')[0]['code']=='RAW_CONTENT_CHANGED'
    bad=document([base('102')]); bad['order_id']='2'; bad['total_count']=2
    with store.db(write=True) as conn:
        assert finance.store_order_financial(conn,'w','10','2',bad,summarize=False)=='review'
    assert any(d['code']=='ORDER_FINANCIAL_COUNT_MISMATCH' for d in store.list_records('financial_decision','w'))


def test_raw_only_live_sync_propagates_mode_resumes_and_requires_explicit_mode_change(monkeypatch):
    failed=True; calls=[]
    async def api(w,shop,path,query,body=None):
        nonlocal failed
        calls.append(path)
        if path=='/finance/202309/statements':
            rows=[{'id':'31','statement_time':110,'currency':'MYR'}] if query['statement_time_ge']<=110<query['statement_time_lt'] else []
            return {'data':{'statements':rows}}
        if '/statements/31/' in path:
            return {'data':{'id':'31','currency':'MYR','total_count':1,'transactions':[{'id':'3','order_id':'1','type':'ORDER'}]}}
        if path=='/order/202309/orders/search':
            rows=[{'id':'1','create_time':105},{'id':'2','create_time':106}]
            return {'data':{'orders':rows[:1] if query['page_size']=='1' else rows,'total_count':2}}
        if '/orders/2/' in path and failed:
            failed=False
            raise RuntimeError('temporary test failure')
        data=document(); data['order_id']=path.split('/orders/')[1].split('/')[0]
        return {'data':data,'request_id':'live-raw-only'}
    monkeypatch.setattr(sync.source,'request',api)
    monkeypatch.setattr(sync,'FLOOR',100); monkeypatch.setattr(sync,'WINDOW',10)
    monkeypatch.setattr(sync.time,'time',lambda:120)
    first=asyncio.run(sync.sync_shop('w','10',raw_only=True))
    assert first['status']=='retry' and first['raw_only'] is True
    assert not summaries()
    discovery_calls=len([p for p in calls if p=='/order/202309/orders/search'])
    finished=asyncio.run(sync.sync_shop('w','10',raw_only=True))
    assert finished['status']=='completed' and finished['run_id']==first['run_id']
    assert len([p for p in calls if p=='/order/202309/orders/search'])==discovery_calls
    assert not summaries()
    assert all(j['raw_only'] for j in sync.jobs('w','finance_order_job',first['run_id']))
    assert all(j['raw_only'] for j in sync.jobs('w','finance_statement_job',first['run_id']))
    count=len(calls)
    with pytest.raises(raw.LedgerError,match='模式不同'):
        asyncio.run(sync.sync_shop('w','10'))
    assert len(calls)==count
    with store.db() as conn:
        assert conn.execute(select(func.count()).select_from(finance.records)).scalar_one()==4
    full=asyncio.run(sync.sync_shop('w','10',refresh=True))
    assert full['status']=='completed' and full['run_id']!=first['run_id'] and not full['raw_only']
    assert len(summaries())==2
