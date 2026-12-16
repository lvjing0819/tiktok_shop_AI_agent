import copy,json
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select,func
from app import order_ledger as ledger,store

@pytest.fixture(autouse=True)
def database(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'canonical.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())

def order():return {'id':'1','create_time':1700000000,'status':'DELIVERED','payment':{'currency':'MYR','payment_method':'card','total_amount':'22'},
    'line_items':[{'id':'11','sku_id':'101','product_id':'1001'},{'id':'12','sku_id':'101','product_id':'1001'},{'id':'13','sku_id':'102','product_id':'1001'}],
    'buyer_message':'private local data'}

def tx(id='21',**changes):return {'id':id,'order_id':'1','type':'ORDER','settlement_amount':'-9.76',**changes}
def insert_tx(conn,row,statement='31'):
    return ledger.record_transaction(conn,'w','10',statement,row,currency='MYR',statement_generated_at=1700000500)

def summary():
    with store.db() as c:return json.loads(c.execute(select(ledger.summaries.c.payload)).scalar_one())

def test_immutable_order_preserves_all_fields_and_aggregates_sku_quantity():
    with store.db(write=True) as c:
        assert ledger.record_order(c,'w','10',order())
        assert not ledger.record_order(c,'w','10',order())
    with store.db() as c:
        row=c.execute(select(ledger.orders)).mappings().one()
        assert 'private local data' not in row['sealed']
        assert ledger.unseal(row['sealed'])['order']==order()
    result=summary();assert result['quantity']==3
    assert {r['sku_id']:r['quantity'] for r in result['sku_items']}=={'101':2,'102':1}
    assert result['net'] is None

def test_same_key_different_content_is_error_and_does_not_update():
    with store.db(write=True) as c:ledger.record_order(c,'w','10',order())
    changed=order();changed['status']='COMPLETED'
    with pytest.raises(ledger.IdentityConflict):
        with store.db(write=True) as c:ledger.record_order(c,'w','10',changed)
    with store.db() as c:assert c.execute(select(ledger.orders.c.status)).scalar_one()=='DELIVERED'

def test_distinct_flows_and_order_adjustment_not_counted_as_quantity():
    with store.db(write=True) as c:
        ledger.record_order(c,'w','10',order())
        assert insert_tx(c,tx())
        assert not insert_tx(c,tx())
        insert_tx(c,tx('22',order_id=None,adjustment_order_id='1',type='PLATFORM_REIMBURSEMENT',settlement_amount='8.70'),statement='32')
    result=summary()
    assert result['order_settlement']=='-9.76' and result['order_adjustments']=='8.70' and result['net']=='-1.06'
    assert result['quantity']==3 and result['financial_record_count']==2
    adjustment=result['order_level_adjustments'][0]
    assert adjustment['compensation_time'] is None
    assert adjustment['statement_generated_at']==1700000500

def test_explicit_compensation_time_is_separate_from_statement_and_sync():
    with store.db(write=True) as c:
        ledger.record_order(c,'w','10',order())
        insert_tx(c,tx('22',type='PLATFORM_REIMBURSEMENT',compensation_time=1700000100))
    adjustment=summary()['order_level_adjustments'][0]
    assert adjustment['compensation_time']==1700000100
    assert adjustment['statement_generated_at']==1700000500
    assert adjustment['first_observed_at']!=1700000100

def test_same_financial_key_different_money_rolls_back():
    with store.db(write=True) as c:insert_tx(c,tx())
    with pytest.raises(ledger.IdentityConflict):
        with store.db(write=True) as c:insert_tx(c,tx(settlement_amount='999'))
    with store.db() as c:assert c.execute(select(func.count()).select_from(ledger.transactions)).scalar_one()==1

def test_no_synthetic_transaction_id_and_conflicting_reference_rejected():
    with pytest.raises(ledger.LedgerError):
        with store.db(write=True) as c:insert_tx(c,{'order_id':'1','type':'ORDER'})
    with pytest.raises(ledger.LedgerError):
        with store.db(write=True) as c:insert_tx(c,tx(adjustment_order_id='2'))

def test_duplicate_response_line_id_is_an_error():
    data=order();data['line_items'].append(copy.deepcopy(data['line_items'][0]))
    with pytest.raises(ledger.IdentityConflict):
        with store.db(write=True) as c:ledger.record_order(c,'w','10',data)

def test_workspace_and_shop_isolation():
    with store.db(write=True) as c:
        ledger.record_order(c,'w','10',order());ledger.record_order(c,'other','10',order());ledger.record_order(c,'w','20',order())
        insert_tx(c,tx())
    with store.db() as c:
        rows=c.execute(select(ledger.summaries)).mappings().all()
        assert len(rows)==3
        assert sum(json.loads(r['payload'])['financial_record_count'] for r in rows)==1

def test_finance_before_order_keeps_raw_then_builds_summary():
    with store.db(write=True) as c:insert_tx(c,tx())
    with store.db() as c:assert c.execute(select(func.count()).select_from(ledger.summaries)).scalar_one()==0
    with store.db(write=True) as c:ledger.record_order(c,'w','10',order())
    assert summary()['net']=='-9.76'

def test_same_platform_transaction_in_another_statement_is_not_a_new_payment():
    with store.db(write=True) as c:insert_tx(c,tx())
    with pytest.raises(ledger.IdentityConflict):
        with store.db(write=True) as c:insert_tx(c,tx(),statement='32')


def test_changed_metadata_of_same_sku_in_one_order_is_not_silently_chosen():
    raw=order();raw['line_items'][1]['product_id']='9999'
    with pytest.raises(ledger.IdentityConflict):
        with store.db(write=True) as c:ledger.record_order(c,'w','10',raw)
    with store.db() as c:assert c.execute(select(func.count()).select_from(ledger.orders)).scalar_one()==0

def test_capture_preserves_payment_and_stops_on_different_second_read(monkeypatch):
    import asyncio
    from app import order_ledger_sync as sync
    async def pages(workspace,shop,path,field,query,body=None):
        if field=='orders':yield {'orders':[{'id':'1'}]},[{'id':'1'}]
        # No bills for this synthetic fixture.
    async def request(*args,**kw):return {'data':{'orders':[order()]}}
    monkeypatch.setattr(sync,'pages',pages);monkeypatch.setattr(sync.source,'request',request)
    result=asyncio.run(sync.sync_shop('w','10',from_time=1700000000,to_time=1700000100))
    assert result['status']=='completed' and result['orders_inserted']==1
    changed=order();changed['payment']['total_amount']='999'
    async def changed_request(*args,**kw):return {'data':{'orders':[changed]}}
    monkeypatch.setattr(sync.source,'request',changed_request)
    with pytest.raises(ledger.IdentityConflict):asyncio.run(sync.sync_shop('w','10',from_time=1700000000,to_time=1700000100))
    assert any(r['status']=='blocked' and r.get('error_code')=='BUSINESS_KEY_CONFLICT' for r in store.list_records('canonical_sync','w'))
    with store.db() as c:assert ledger.unseal(c.execute(select(ledger.orders.c.sealed)).scalar_one())['order']['payment']['total_amount']=='22'

def test_dashboard_uses_orders_and_ledger_only_after_completed_capture():
    from app import analytics_sources as sources,analytics as analytics
    from datetime import datetime,timezone
    from app.analytics_sources import Window
    window=Window(start_date='2023-11-14',end_date='2023-11-15')
    with store.db(write=True) as c:
        ledger.record_order(c,'w','10',order());insert_tx(c,tx())
        insert_tx(c,tx('22',order_id=None,adjustment_order_id='1',type='PLATFORM_REIMBURSEMENT',settlement_amount='8.70'),statement='32')
    store.save({'id':'run','shop_id':'10','status':'running','started_at':1,'from_time':1688169600,'to_time':1800000000},'canonical_sync','w')
    assert ledger.dashboard_snapshot('w','10','finance',window,'UTC') is None
    store.save({'id':'run','shop_id':'10','status':'completed','started_at':1,'finished_at':2,'from_time':1688169600,'to_time':1800000000},'canonical_sync','w')
    snap=ledger.dashboard_snapshot('w','10','finance',window,'UTC')
    result=analytics.aggregate_canonical_finance(snap['data'],'MYR')
    assert result['net_settlement']=='-1.06' and result['order_count']==1
    assert result['adjustments'][0]['amount']=='8.70'
    assert result['negative']['amount']=='-1.06'
    order_snap=ledger.dashboard_snapshot('w','10','orders',window,'UTC')
    assert 'buyer_message' not in order_snap['data']['rows'][0]
