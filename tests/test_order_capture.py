import asyncio
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, func
from app import store, order_capture as capture, order_ledger as raw


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'orders.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY', Fernet.generate_key().decode())


def order(oid='1', created=100):
    return {'id': oid, 'create_time': created, 'status': 'IN_TRANSIT',
        'payment': {'total_amount': '36.76', 'shipping_fee': '0', 'new_api_field': 'kept'},
        'line_items': [{'id': oid+'1', 'sku_id': '101', 'sale_price': '18.39'},
                       {'id': oid+'2', 'sku_id': '101', 'sale_price': '18.37'}]}


def test_lossless_split_same_sku_different_prices_and_idempotency():
    o = order()
    with store.db(write=True) as c:
        assert capture.persist(c, 'w', '10', o)
        assert not capture.persist(c, 'w', '10', o)
    with store.db() as c:
        h = c.execute(select(capture.headers)).mappings().one()
        lines = c.execute(select(capture.items).order_by(capture.items.c.line_item_id)).mappings().all()
        rebuilt = raw.unseal(h['sealed']); rebuilt['line_items'] = [raw.unseal(r['sealed']) for r in lines]
        assert rebuilt == o
        assert all('quantity' not in raw.unseal(r['sealed']) for r in lines)
        assert [r['sku_id'] for r in lines] == ['101', '101']


def test_changed_line_and_changed_line_set_error():
    with store.db(write=True) as c:
        capture.persist(c, 'w', '10', order())
    for mode in ('price', 'removed'):
        changed = order()
        if mode == 'price': changed['line_items'][0]['sale_price'] = '99'
        else: changed['line_items'].pop()
        with pytest.raises(raw.IdentityConflict), store.db(write=True) as c:
            capture.persist(c, 'w', '10', changed)
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(capture.items)).scalar() == 2


def test_page_rollback_when_later_order_conflicts():
    with store.db(write=True) as c:
        capture.persist(c, 'w', '10', order())
    with pytest.raises(raw.IdentityConflict), store.db(write=True) as c:
        capture.persist(c, 'w', '10', order('2'))
        changed = order(); changed['payment']['total_amount'] = '99'
        capture.persist(c, 'w', '10', changed)
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(capture.headers)).scalar() == 1


def test_time_boundaries_overlap_and_inclusive_lower_exclusive_upper(monkeypatch):
    monkeypatch.setattr(capture, 'WINDOW', 10)
    monkeypatch.setattr(capture, 'OVERLAP', 5)
    orders = [order('1', 100), order('2', 109), order('3', 110), order('4', 119), order('5', 120)]
    calls = []
    async def api(w, s, path, query, body=None):
        if path.endswith('/search'):
            if not body: return {'data': {'orders': orders[:1], 'total_count': len(orders)}}
            lo, hi = body['create_time_ge'], body['create_time_lt']; calls.append((lo, hi))
            rows = [o for o in orders if lo <= o['create_time'] < hi]
            return {'data': {'orders': rows, 'total_count': len(rows)}}
        return {'data': {'orders': [o for o in orders if o['id'] in query['ids'].split(',')]}}
    monkeypatch.setattr(capture, 'call', api)
    result = asyncio.run(capture.sync('w', '10', now=120))
    assert result['status'] == 'completed' and result['orders_inserted'] == 4
    assert calls == [(100, 110), (110, 120)]
    key = result['id']; result['next_at'] = 0; store.save(result, 'order_capture', 'w')
    result = asyncio.run(capture.sync('w', '10', now=121))
    assert calls[-1] == (115, 121)
    assert result['orders_inserted'] == 1 and result['watermark'] == 121
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(capture.headers)).scalar() == 5


def test_failed_detail_does_not_advance_checkpoint(monkeypatch):
    async def api(w, s, path, query, body=None):
        if path.endswith('/search'): return {'data': {'orders': [order()], 'total_count': 1}}
        return {'data': {'orders': []}}
    monkeypatch.setattr(capture, 'call', api)
    with pytest.raises(raw.LedgerError): asyncio.run(capture.sync('w', '10', now=200))
    state = store.get(capture.source.key('order_capture_v1', 'w', '10'), 'order_capture', 'w')
    assert state['cursor'] == 100 and state['status'] == 'retry'
    with store.db() as c:
        assert c.execute(select(func.count()).select_from(capture.headers)).scalar() == 0


def test_terminal_empty_page_without_orders_requires_exact_count(monkeypatch):
    async def api(w, s, path, query, body=None):
        if path.endswith('/search'):
            if query.get('page_token'):
                return {'data': {'total_count': 1, 'next_page_token': ''}}
            data = {'orders': [order()], 'total_count': 1}
            if body: data['next_page_token'] = 'last'
            return {'data': data}
        return {'data': {'orders': [order()]}}
    monkeypatch.setattr(capture, 'call', api)
    result = asyncio.run(capture.sync('w', '10', now=200))
    assert result['status'] == 'completed' and result['orders_seen'] == 1


def test_approved_fields_update_with_encrypted_history_and_no_duplicates():
    original = order()
    original['update_time'] = 101
    original['line_items'][0]['sku_image'] = 'old'
    with store.db(write=True) as c:
        capture.persist(c, 'w', '10', original)
    changed = order()
    changed['update_time'] = 102
    changed['line_items'][0]['sku_image'] = 'new'
    with store.db(write=True) as c:
        assert not capture.persist(c, 'w', '10', changed)
        assert not capture.persist(c, 'w', '10', changed)
    history = store.list_records('order_field_change', 'w')
    assert len(history) == 2
    assert all('before' in raw.unseal(r['sealed_change']) for r in history)
    with store.db() as c:
        assert raw.unseal(c.execute(select(capture.headers.c.sealed)).scalar_one())['update_time'] == 102
    rejected = order()
    rejected['update_time'] = 103
    rejected['line_items'][0]['sale_price'] = '999'
    with pytest.raises(raw.IdentityConflict), store.db(write=True) as c:
        capture.persist(c, 'w', '10', rejected)
    assert len(store.list_records('order_field_change', 'w')) == 2


def test_status_and_logistics_updates_keep_index_and_encrypted_history_consistent():
    original = order(); original.update(collection_time=None,delivery_time=None,update_time=101)
    with store.db(write=True) as c: capture.persist(c,'w','10',original)
    changed = order(); changed.update(status='DELIVERED',collection_time=120,delivery_time=130,update_time=131)
    with store.db(write=True) as c:
        assert not capture.persist(c,'w','10',changed)
        assert not capture.persist(c,'w','10',changed)
    with store.db() as c:
        saved=c.execute(select(capture.headers)).mappings().one()
        assert saved['status']=='DELIVERED' and raw.unseal(saved['sealed'])=={k:v for k,v in changed.items() if k!='line_items'}
        assert saved['content_hash']==raw.digest(raw.unseal(saved['sealed']))
    history=store.list_records('order_field_change','w')
    assert len(history)==1 and history[0]['policy']==capture.POLICY
    changes=raw.unseal(history[0]['sealed_change'])
    assert changes['before']=={'status':'IN_TRANSIT','collection_time':None,'delivery_time':None,'update_time':101}
    assert changes['after']=={'status':'DELIVERED','collection_time':120,'delivery_time':130,'update_time':131}


def test_approved_header_change_does_not_bypass_unauthorized_line_change():
    with store.db(write=True) as c: capture.persist(c,'w','10',order())
    changed=order(); changed['status']='DELIVERED'; changed['line_items'][0]['sale_price']='99'
    with pytest.raises(raw.IdentityConflict), store.db(write=True) as c:
        capture.persist(c,'w','10',changed)
    assert not store.list_records('order_field_change','w')
    with store.db() as c:
        saved=c.execute(select(capture.headers)).mappings().one()
        assert saved['status']=='IN_TRANSIT' and raw.unseal(saved['sealed'])['status']=='IN_TRANSIT'


@pytest.mark.parametrize('blocked', [False,True])
def test_legacy_conflict_reopens_only_for_approved_fields_and_rechecks_live_api(monkeypatch,blocked):
    original=order()
    with store.db(write=True) as c: capture.persist(c,'w','10',original)
    key=capture.source.key('order_capture_v1','w','10')
    state={'id':key,'shop_id':'10','mode':'incremental','status':'conflict','table':capture.headers.name,
        'changed_fields':['status','delivery_time','update_time']+(['payment'] if blocked else []),
        'cursor':100,'from_time':100,'to_time':200,'orders_seen':0,'orders_inserted':0,'page_token':'','page_seen_ids':[],'page_count':0}
    store.save(state,'order_capture','w')
    calls=[]
    changed=order(); changed.update(status='DELIVERED',delivery_time=150,update_time=151)
    async def api(w,s,path,query,body=None):
        calls.append(path)
        if path.endswith('/search'): return {'data':{'orders':[changed],'total_count':1}}
        return {'data':{'orders':[changed]}}
    monkeypatch.setattr(capture,'call',api)
    result=asyncio.run(capture.sync('w','10',now=210))
    if blocked:
        assert result['status']=='conflict' and not calls
        assert not store.list_records('order_field_change','w')
    else:
        assert result['status']=='completed' and result['watermark']==200
        assert result['resolved_policy']==capture.POLICY and len(calls)==2
        assert result['changed_fields'] is None and result['business_key'] is None
        assert len(store.list_records('order_field_change','w'))==1


def test_failed_page_commit_keeps_old_cursor_and_rolls_back_approved_history(monkeypatch):
    from contextlib import contextmanager
    original=order()
    with store.db(write=True) as c: capture.persist(c,'w','10',original)
    changed=order(); changed.update(status='DELIVERED',delivery_time=150,update_time=151)
    async def api(w,s,path,query,body=None):
        if path.endswith('/search'): return {'data':{'orders':[changed],'total_count':1}}
        return {'data':{'orders':[changed]}}
    monkeypatch.setattr(capture,'call',api)
    actual_db=store.db
    failed=False
    @contextmanager
    def db(write=False):
        nonlocal failed
        with actual_db(write=write) as conn:
            yield conn
            if write and not failed and conn.execute(select(capture.headers.c.status)).scalar_one()=='DELIVERED':
                failed=True
                raise RuntimeError('simulated commit failure')
    monkeypatch.setattr(store,'db',db)
    with pytest.raises(RuntimeError): asyncio.run(capture.sync('w','10',now=200))
    state=store.get(capture.source.key('order_capture_v1','w','10'),'order_capture','w')
    assert state['status']=='retry' and state['cursor']==100 and state['orders_seen']==0
    assert not store.list_records('order_field_change','w')
    with store.db() as c:
        assert c.execute(select(capture.headers.c.status)).scalar_one()=='IN_TRANSIT'


def test_line_status_updates_are_encrypted_idempotent_and_do_not_bypass_price_changes():
    import copy
    original=order(); original['line_items'][0].update(display_status='AWAITING_COLLECTION',package_status='PROCESSING',sku_image='old')
    with store.db(write=True) as c: capture.persist(c,'w','10',original)
    changed=copy.deepcopy(original)
    changed['line_items'][0].update(display_status='IN_TRANSIT',package_status='FULFILLING',sku_image='new')
    with store.db(write=True) as c:
        assert not capture.persist(c,'w','10',changed)
        assert not capture.persist(c,'w','10',changed)
    events=store.list_records('order_field_change','w')
    assert len(events)==1 and events[0]['policy']==capture.POLICY
    change=raw.unseal(events[0]['sealed_change'])
    assert change['before']=={'display_status':'AWAITING_COLLECTION','package_status':'PROCESSING','sku_image':'old'}
    assert change['after']=={'display_status':'IN_TRANSIT','package_status':'FULFILLING','sku_image':'new'}
    rejected=copy.deepcopy(changed)
    rejected['line_items'][0].update(display_status='DELIVERED',package_status='COMPLETED',sale_price='999')
    with pytest.raises(raw.IdentityConflict),store.db(write=True) as c:
        capture.persist(c,'w','10',rejected)
    assert len(store.list_records('order_field_change','w'))==1
    with store.db() as c:
        saved=c.execute(select(capture.items).where(capture.items.c.line_item_id=='11')).mappings().one()
        assert raw.unseal(saved['sealed'])==changed['line_items'][0]
        assert saved['content_hash']==raw.digest(changed['line_items'][0])


def test_line_status_conflict_restores_checkpoint_only_after_live_verification(monkeypatch):
    import copy
    original=order(); original['line_items'][0].update(display_status='IN_TRANSIT',package_status='FULFILLING')
    with store.db(write=True) as c: capture.persist(c,'w','10',original)
    key=capture.source.key('order_capture_v1','w','10')
    store.save({'id':key,'shop_id':'10','mode':'incremental','status':'conflict','table':capture.items.name,
        'changed_fields':['display_status','package_status','sku_image'],'cursor':100,'from_time':100,'to_time':200,
        'orders_seen':0,'orders_inserted':0,'page_token':'','page_seen_ids':[],'page_count':0},'order_capture','w')
    changed=copy.deepcopy(original); changed['line_items'][0].update(display_status='DELIVERED',package_status='COMPLETED',sku_image='new')
    calls=[]
    async def api(w,s,path,query,body=None):
        calls.append(path)
        return {'data':{'orders':[changed],'total_count':1}}
    monkeypatch.setattr(capture,'call',api)
    result=asyncio.run(capture.sync('w','10',now=210))
    assert result['status']=='completed' and result['watermark']==200
    assert len(calls)==2 and result['resolved_policy']==capture.POLICY and result['changed_fields'] is None
    assert len(store.list_records('order_field_change','w'))==1


@pytest.mark.parametrize('blank',[None,''])
def test_tracking_fill_and_approved_rts_deadline_keep_encrypted_before_after(blank):
    import copy
    original=order(); original.update(tracking_number=blank,rts_time=None,cancel_order_sla_time=150)
    original['line_items'][0].update(tracking_number=blank,rts_time=None)
    with store.db(write=True) as conn: capture.persist(conn,'w','10',original)
    changed=copy.deepcopy(original); changed.update(tracking_number='TRACK-123',rts_time=120,cancel_order_sla_time=200)
    changed['line_items'][0].update(tracking_number='TRACK-123',rts_time=120)
    with store.db(write=True) as conn:
        assert not capture.persist(conn,'w','10',changed)
        assert not capture.persist(conn,'w','10',changed)
    history=store.list_records('order_field_change','w')
    assert len(history)==2
    for event in history:
        change=raw.unseal(event['sealed_change'])
        assert capture.changes_allowed(event['table'],change['before'],change['after'],event['fields'])
        assert change['before']['tracking_number']==blank and change['after']['tracking_number']=='TRACK-123'


@pytest.mark.parametrize('before,after',[('TRACK-A','TRACK-B'),('TRACK-A',None),('TRACK-A',''),
    ('',42),('',False),('','   ')])
def test_tracking_replacement_clear_or_invalid_fill_still_blocks_entire_order(before,after):
    import copy
    original=order(); original['tracking_number']=before
    with store.db(write=True) as conn: capture.persist(conn,'w','10',original)
    changed=copy.deepcopy(original); changed.update(tracking_number=after,status='DELIVERED',rts_time=150)
    with pytest.raises(raw.IdentityConflict),store.db(write=True) as conn:
        capture.persist(conn,'w','10',changed)
    assert not store.list_records('order_field_change','w')
    with store.db() as conn:
        row=conn.execute(select(capture.headers)).mappings().one()
        assert row['status']=='IN_TRANSIT' and raw.unseal(row['sealed'])['tracking_number']==before


def test_line_tracking_replacement_blocks_permitted_header_update():
    import copy
    original=order(); original['line_items'][0]['tracking_number']='TRACK-A'
    with store.db(write=True) as conn: capture.persist(conn,'w','10',original)
    changed=copy.deepcopy(original); changed.update(status='DELIVERED',rts_time=150)
    changed['line_items'][0]['tracking_number']='TRACK-B'
    with pytest.raises(raw.IdentityConflict),store.db(write=True) as conn:
        capture.persist(conn,'w','10',changed)
    assert not store.list_records('order_field_change','w')


@pytest.mark.parametrize('table_name,blank',[(capture.headers.name,True),(capture.headers.name,False),
    (capture.items.name,True),(capture.items.name,False)])
def test_tracking_conflict_reopens_only_empty_original_and_requires_live_recheck(monkeypatch,table_name,blank):
    import copy
    original=order(); original['tracking_number']=None if blank else 'TRACK-A'
    original['line_items'][0]['tracking_number']='' if blank else 'TRACK-A'
    with store.db(write=True) as conn: capture.persist(conn,'w','10',original)
    key=capture.source.key('order_capture_v1','w','10')
    business={'shop_id':'10','order_id':'1'}
    if table_name==capture.items.name: business['line_item_id']='11'
    store.save({'id':key,'shop_id':'10','mode':'incremental','status':'conflict','table':table_name,'business_key':business,
        'changed_fields':['tracking_number'],'cursor':100,'from_time':100,'to_time':200,'orders_seen':0,'orders_inserted':0,
        'page_token':'','page_seen_ids':[],'page_count':0},'order_capture','w')
    changed=copy.deepcopy(original); changed['tracking_number']='TRACK-B'; changed['line_items'][0]['tracking_number']='TRACK-B'
    calls=[]
    async def api(w,s,path,query,body=None):
        calls.append(path); return {'data':{'orders':[changed],'total_count':1}}
    monkeypatch.setattr(capture,'call',api)
    result=asyncio.run(capture.sync('w','10',now=210))
    if blank:
        assert len(calls)==2 and result['status']=='completed' and result['watermark']==200
        assert len(store.list_records('order_field_change','w'))==2
    else:
        assert not calls and result['status']=='conflict' and result['cursor']==100
        assert not store.list_records('order_field_change','w')


def test_conflict_carries_encrypted_before_after_without_updating_order():
    original=order();original['tracking_number']='OLD'
    with store.db(write=True) as conn:capture.persist(conn,'w','10',original)
    changed=order();changed['tracking_number']='NEW'
    with pytest.raises(raw.IdentityConflict) as caught, store.db(write=True) as conn:
        capture.persist(conn,'w','10',changed)
    evidence=raw.unseal(caught.value.sealed_conflict)
    assert evidence=={'before':{'tracking_number':'OLD'},'after':{'tracking_number':'NEW'}}
    with store.db() as conn:
        assert raw.unseal(conn.execute(select(capture.headers.c.sealed)).scalar_one())['tracking_number']=='OLD'


@pytest.mark.parametrize('old,new', [({},''),({'tracking_number':None},''),({'tracking_number':''},None)])
def test_empty_tracking_representation_preserved(old,new):
    original=order();original.update(old);original['line_items'][0].update(old)
    changed=order();changed.update(status='DELIVERED',tracking_number=new)
    changed['line_items'][0].update(tracking_number=new,display_status='DELIVERED')
    with store.db(write=True) as c:
        capture.persist(c,'w','10',original)
        capture.persist(c,'w','10',changed)
        for t in (capture.headers,capture.items):
            saved=raw.unseal(c.execute(select(t.c.sealed)).scalars().first())
            assert {k:v for k,v in saved.items() if k=='tracking_number'}==old


@pytest.mark.parametrize('who',['BUYER','SYSTEM'])
def test_matched_cancel_requires_entire_order(who):
    from app import order_policy_runtime as runtime,field_rules
    with store.db(write=True) as c:
        runtime.save_policy(c,'w','ALL',[],'explicit',rules=field_rules.cancellation_rules())
        capture.persist(c,'w','10',order())
    runtime.acknowledge('w','10')
    assert store.get(runtime.runtime_id('10',workspace='w'),'order_policy_runtime','w')['loaded']
    changed=order()
    changed.update(status='CANCELLED',cancel_reason='reason',cancel_time=123,cancellation_initiator=who)
    for line in changed['line_items']:line.update(cancel_reason='reason',cancel_user=who)
    for target,key,value in [(changed,'cancel_time',0),(changed,'status','IN_TRANSIT'),(changed,'cancellation_initiator','SELLER'),
                             (changed['line_items'][1],'cancel_reason','other'),(changed['line_items'][0],'cancel_user',None)]:
        saved=target[key];target[key]=value
        with pytest.raises(raw.IdentityConflict),store.db(write=True) as c:
            capture.persist(c,'w','10',changed)
        target[key]=saved
    from app.database_resolution import build_plan
    old=order()
    before=[{'table':capture.headers.name,'line_item_id':None,'value':{k:v for k,v in old.items() if k!='line_items'}}]
    before.extend({'table':capture.items.name,'line_item_id':line['id'],'value':line} for line in old['line_items'])
    _,changes,supported,_=build_plan(before,changed,'w','10')
    assert supported and changes and all(change['evidence_check']['allowed'] for change in changes)
    with store.db(write=True) as c:
        capture.persist(c,'w','10',changed)
        assert c.execute(select(capture.headers.c.status)).scalar_one()=='CANCELLED'
        assert all(raw.unseal(x)['cancel_user']==who for x in c.execute(select(capture.items.c.sealed)).scalars())
