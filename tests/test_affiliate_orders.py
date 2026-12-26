import asyncio
import copy
import time
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select,func
from fastapi.testclient import TestClient
from app import store,affiliate_orders as model,order_ledger as raw


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'affiliate.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())


def sku(sid='100',creator='alice',**extra):
    return {'sku_id':sid,'product_id':'200','creator_username':creator,'content_id':'300','quantity':1,
        'settlement_status':'To-SETTLE','estimated_paid_commission':{'amount':'0','currency':'MYR'},
        'actual_paid_commission':{},**extra}


def order(oid='1',skus=None):return {'id':oid,'create_time':100,'delivery_time':0,'skus':skus if skus is not None else [sku()]}
def page(rows,total=None,token=''):
    return {'response':{'code':0,'request_id':'r','data':{'orders':rows,
        'total_count':sum(len(o['skus']) for o in rows) if total is None else total,'next_page_token':token}},'retrieved_at':200}
def ingest(pages,workspace='default'):
    with store.db(write=True) as conn:return model.ingest(conn,workspace,'10',pages,90,110)
def rows():
    with store.db() as conn:return conn.execute(select(model.orders)).mappings().all()


def test_cross_page_same_order_keeps_every_distinct_sku_and_attribution():
    pages=[page([order()],3,'next'),page([order(skus=[sku('101'),sku('100','bob')])],3)]
    result=ingest(pages);saved=rows()[0]
    assert result['complete'] and result['order_count']==1 and result['attribution_count']==3
    assert saved['creator_usernames']==['alice','bob'] and len(saved['skus'])==3
    assert saved['skus'][0]['actual_paid_commission']=={}
    assert saved['skus'][0]['estimated_paid_commission']['amount']=='0'
    assert saved['delivery_time']==0 and saved['status'] is None
    assert raw.unseal(saved['sealed'])['skus']==[sku(),sku('101'),sku('100','bob')]
    capture=store.get(result['read_id'],'affiliate_api_read')
    assert raw.unseal(capture['sealed_pages'])==pages


def test_repeated_sync_is_one_row_and_does_not_change_observed_version():
    ingest([page([order()])]);first=rows()[0]
    result=ingest([page([order()])]);saved=rows()[0]
    assert len(rows())==1 and result['unchanged']==1 and result['inserted']==0
    assert first['observed_at']==saved['observed_at'] and saved['last_checked_at']>=first['last_checked_at']


def test_same_sku_multiple_content_and_collaboration_is_preserved_without_fake_line_id():
    entries=[sku(content_id='301'),sku(target_collaboration_id='401')]
    assert ingest([page([order(skus=entries)])])['complete']
    assert rows()[0]['skus']==entries


@pytest.mark.parametrize('pages',[
    [page([order()],2)], [page([order()],1,'unread')],
    [page([order()],2,'again'),page([order('2')],2,'again')],
    [page([order()],2,'next'),page([order('2')],3)],
    [page([order(skus=[sku(),sku()])])],
    [page([{**order(),'create_time':110}])],
    [page([{**order(),'id':1}])],
    [page([{**order(),'skus':[sku(quantity=True)]}])],
    [page([order()],1,'next'),page([{**order(),'delivery_time':101}],1)],
])
def test_bad_pages_are_retained_and_never_published(pages):
    result=ingest(pages)
    assert not result['complete'] and not rows()
    assert store.get(result['read_id'],'affiliate_api_read')['sealed_pages']
    assert len(store.list_records('affiliate_order_decision'))==1


def test_extra_terminal_empty_page_proved_by_total():
    terminal={'response':{'code':0,'data':{'total_count':1}},'retrieved_at':200}
    assert ingest([page([order()],1,'extra'),terminal])['complete']


def test_changed_content_retained_not_overwritten_other_orders_continue():
    ingest([page([order()])]);changed=order(skus=[sku(actual_paid_commission={'amount':'2','currency':'MYR'})])
    result=ingest([page([changed,order('2')])])
    assert not result['complete'] and result['inserted']==1
    assert rows()[0]['skus'][0]['actual_paid_commission']=={}
    decision=store.get(result['decisions'][0],'affiliate_order_decision')
    assert raw.unseal(decision['sealed_evidence'])['after']==changed
    assert decision['business_key']=={'order_id':'1'}
    # New request ID must not create another notification for identical changes.
    again=page([changed,order('2')]);again['response']['request_id']='different'
    ingest([again]);assert len(store.list_records('affiliate_order_decision'))==1


def test_missing_order_is_not_silently_deleted():
    ingest([page([order()])]);result=ingest([page([],0)])
    assert not result['complete'] and len(rows())==1
    assert store.list_records('affiliate_order_decision')[0]['code']=='AFFILIATE_ORDER_MISSING'


def test_native_sku_order_does_not_make_business_change():
    first=order(skus=[sku(),sku('101')]);ingest([page([first])])
    first['skus'].reverse()
    assert ingest([page([first])])['unchanged']==1


def test_workspace_primary_key_and_metadata_and_exact_filters():
    ingest([page([order(skus=[sku('100','alice'),sku('101','bob')])])])
    ingest([page([order('2',skus=[sku('1000','alice2')])])])
    ingest([page([order()])],workspace='other')
    from app.main import app
    c=TestClient(app)
    r=c.get('/api/affiliate-data/orders?shop_id=10&sku_id=100&creator_username=alice').json()
    assert r['total']==1 and r['rows'][0]['order_id']=='1' and 'sealed' not in r['rows'][0]
    assert c.get('/api/affiliate-data/orders?shop_id=10&creator_username=alic').json()['total']==0
    assert c.get('/api/affiliate-data/orders?shop_id=10&sku_id=101&creator_username=alice').json()['total']==0
    assert c.get('/api/affiliate-data/orders?shop_id=10',headers={'X-Shop-ID':'other'}).json()['total']==1
    assert c.get('/api/affiliate-data/orders?shop_id=10&page_size=1000').status_code==422
    catalog=c.get('/api/database/catalog').json()
    table=next(t for t in catalog['tables'] if t['name']==model.TABLE_NAME)
    assert table['row_count']==2 and table['primary_key']==['workspace','shop_id','order_id']
    assert all(any('\u4e00'<=ch<='\u9fff' for ch in col['description']) for col in table['columns'])
    from app.field_catalog import label
    assert label(model.TABLE_NAME,'skus[].actual_paid_commission')=='实际标准佣金'


def test_conflict_appears_in_inbox_with_chinese_evidence_no_unrelated_order_buttons():
    ingest([page([order()])]);ingest([page([order(skus=[sku(quantity=2)])])])
    from app.database_notifications import inbox
    result=inbox('default');notice=next(i for i in result['items'] if i['source_kind']=='affiliate_order_decision')
    assert notice['active'] and notice['business_key']=={'order_id':'1'}
    assert notice['title']=='联盟订单需要确认' and notice['comparison']
    assert 'apply' not in notice['actions'] and 'recheck' in notice['actions'] and 'ignore' not in notice['actions']
    assert 'skus' in [v['field'] for v in notice['comparison']]


def test_full_pagination_has_no_order_only_deduplication():
    async def call(w,s,path,q,body):
        assert path==model.ENDPOINT and body=={'create_time_ge':90,'create_time_lt':110}
        return (page([order()],2,'next') if not q.get('page_token') else page([order(skus=[sku('101')])],2))['response']
    pages=asyncio.run(model.read_window('default','10',90,110,call=call))
    assert len(pages)==2 and ingest(pages)['attribution_count']==2


def test_dashboard_worker_uses_unmodified_pages_and_preserves_collaboration_rows(monkeypatch):
    from datetime import date
    from app import analytics_sources as source
    shop={'id':'10','region':'MY','name':'shop','timezone':'Asia/Kuala_Lumpur','currency':'MYR'}
    window=source.Window(start_date=date(2026,11,1),end_date=date(2026,11,1))
    created=source.bounds(window,shop['timezone'])['create_time_ge']
    one=order(skus=[sku(target_collaboration_id='400')]);one['create_time']=created
    two=order(skus=[sku(target_collaboration_id='401')]);two['create_time']=created
    async def request(w,s,path,query,body=None):
        return (page([one],2,'next') if not query.get('page_token') else page([two],2))['response']
    monkeypatch.setattr(source,'shops',lambda workspace:[shop])
    monkeypatch.setattr(source,'request',request)
    job=source.enqueue('default',window,source_names=['affiliate'],include_previous=False)
    assert source.process_one([job['id']])
    saved=rows()[0]
    assert [s['target_collaboration_id'] for s in saved['skus']]==['400','401']
    snapshot=source.snapshot('default','10','affiliate',window)
    assert snapshot['complete'] and len(snapshot['data']['rows'][0]['skus'])==2
    assert '_affiliate_pages' not in snapshot


def test_different_workspaces_can_maintain_field_names_without_collisions():
    from app import field_catalog as catalog
    ingest([page([order()])]);ingest([page([order()])],workspace='other')
    current=next(r for r in catalog.listing('other',model.TABLE_NAME)['items'] if r['field']=='skus[].quantity')
    catalog.maintain_name('other',model.TABLE_NAME,'skus[].quantity','商品购买件数',current['version'])
    with catalog.names_scope('other'):assert catalog.label(model.TABLE_NAME,'skus[].quantity')=='商品购买件数'
    with catalog.names_scope('default'):assert catalog.label(model.TABLE_NAME,'skus[].quantity')=='商品数量'


def test_approved_progression_readback_and_guard_existing_amounts():
    old=order()
    old['skus'][0]['price']={'amount':'22','currency':'MYR'}
    ingest([page([old])])
    new=copy.deepcopy(old);new['delivery_time']=200
    new['skus'][0].update(settlement_status='SETTLED',actual_paid_commission={'amount':'2','currency':'MYR'})
    assert ingest([page([new])])['updated']==1
    assert ingest([page([new])])['unchanged']==1
    assert raw.unseal(rows()[0]['sealed'])==new
    assert len(store.list_records('affiliate_order_history'))==1
    for field,value in [('actual_paid_commission',{'amount':'3','currency':'MYR'}),('actual_paid_commission',{}),
                        ('creator_username','someone'),('settlement_status','To-SETTLE'),('quantity',2)]:
        changed=copy.deepcopy(new);changed['skus'][0][field]=value
        assert not ingest([page([changed])])['complete']
        assert raw.unseal(rows()[0]['sealed'])==new


def test_ineligible_and_zero_are_valid_but_mass_rename_and_wrong_currency_are_not():
    old=order();old['skus'][0]['price']={'amount':'1','currency':'THB'}
    new=copy.deepcopy(old)
    new['skus'][0].update(settlement_status='INELIGIBLE',actual_commission_base={'amount':'0','currency':'THB'})
    assert model.allowed_change(old,new)
    new['skus'][0]['actual_commission_base']['currency']='MYR'
    assert not model.allowed_change(old,new)
    assert not model.allowed_change(old,order(skus=[sku(creator='new')]))


def test_recent_overlap_can_refresh_values_but_cannot_fill_a_missing_history_scan():
    with store.db(write=True) as conn:
        w,s='default','10'
        model.ingest(conn,w,s,[page([order()])],90,110,queried_at=2)
        capture=dict(id=raw.digest([w,s,'affiliate_history']),shop_id=s,status='completed',policy=model.POLICY,
                     started_at=1,finished_at=3,from_time=90,to_time=110,earliest_request_id='first')
        store.put(conn,'affiliate_order_capture',capture,w)
        model.ingest(conn,w,s,[page([{**order(),'delivery_time':120}])],95,105,queried_at=4)
        assert model.readiness(w,s,conn)['ready']
        store.put(conn,'affiliate_order_capture',{**capture,'to_time':111},w)
        assert {'code':'AFFILIATE_HISTORY_GAP'} in model.readiness(w,s,conn)['blockers']


def test_shared_rules_receipt_is_scoped_and_rejects_version_collision():
    from app import database_update_rules as rules
    with store.db(write=True) as conn:
        rules.register(conn,'default')
        rules.register(conn,'default')
        assert not store.get(rules.RULES['version'],rules.KIND,'other',conn)
        store.put(conn,rules.KIND,dict(id=rules.RULES['version'],rules={}))
        with pytest.raises(ValueError):
            rules.register(conn,'default')
