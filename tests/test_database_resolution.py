import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select
from app import store, order_capture as orders, order_ledger as raw, database_resolution as resolution
from app import database_notifications as notices
from app.main import app


@pytest.fixture
def setup(tmp_path,monkeypatch,independent_reviewer_model):
    # Drain the asynchronous review queue synchronously for legacy lifecycle assertions.
    from app import conflict_assistant as assistant
    monkeypatch.setenv('MODEL_MODE','bailian')
    monkeypatch.setattr(assistant.model,'message',lambda messages: {'content':'请核对差异。'})
    check=resolution.verify
    def drain(w,key):
        result=check(w,key)
        if result.get('review_pending'):
            assistant.audit(w,key)
            return resolution.public(store.get(key,'database_resolution',w))
        return result
    monkeypatch.setattr(resolution,'verify',drain)
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'db.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    original={'id':'10','create_time':100,'status':'IN_TRANSIT','tracking_number':'OLD',
              'line_items':[{'id':'101','sku_id':'9','sale_price':'20'}]}
    with store.db(write=True) as conn:orders.persist(conn,'default','1',original)
    store.save({'id':'capture','shop_id':'1','status':'conflict','table':orders.headers.name,
        'business_key':{'order_id':'10','shop_id':'1'},'changed_fields':['tracking_number'],'cursor':100},'order_capture')
    store.save({'id':'schedule','shop_id':'1','kind':'orders','status':'blocked','next_at':999,'enabled':True},'capture_schedule')
    fresh={**original,'tracking_number':'NEW'}
    async def fetch(*args):return fresh
    monkeypatch.setattr(resolution,'fetch_order',fetch)
    event=notices.inbox('default')['items'][0]
    client=TestClient(app)
    return client,event,fresh


def send(setup, action, plan_id=None, workspace=None, adopt_rule_ids=None):
    client,event,_=setup
    return client.post('/api/database/notifications/'+event['id']+'/resolve',
        headers={'X-Shop-ID':workspace} if workspace else {},
        json={'source_hash':event['source_hash'],'action':action,'plan_id':plan_id,'adopt_rule_ids':adopt_rule_ids or []})


def saved_tracking():
    with store.db() as conn:return raw.unseal(conn.execute(select(orders.headers.c.sealed)).scalar_one())['tracking_number']


def test_recheck_only_previews_and_apply_is_one_time_idempotent(setup):
    result=send(setup,'recheck').json()
    assert result['status']=='ready' and result['can_apply'] is True
    assert result['changes'][0]['before']=='OLD' and result['changes'][0]['after']=='NEW'
    assert saved_tracking()=='OLD' and store.get('capture','order_capture')['status']=='conflict'
    assert 'sealed_plan' not in result
    plan_id=result['plan_id']
    result=send(setup,'apply',plan_id).json()
    assert result['status']=='applied' and saved_tracking()=='NEW'
    assert store.get('capture','order_capture')['cursor']==100
    assert store.get('capture','order_capture')['status']=='retry'
    assert store.get('schedule','capture_schedule')['status']=='retry'
    assert 'tracking_number' not in orders.APPROVED_FIELDS[orders.headers.name]
    history=store.list_records('order_field_change');assert len(history)==1
    assert raw.unseal(history[0]['sealed_change'])['after']['tracking_number']=='NEW'
    assert send(setup,'apply',plan_id).json()['status']=='applied'
    assert len(store.list_records('order_field_change'))==1
    event=notices.inbox('default')['items'][0]
    assert event['active'] is False and event['resolution']['status']=='applied'


def test_api_changes_after_preview_invalidate_confirmation(setup):
    plan=send(setup,'recheck').json();setup[2]['tracking_number']='CHANGED_AGAIN'
    result=send(setup,'apply',plan['plan_id']).json()
    assert result['status']=='failed' and '运单号' in result['message'] and result['relevant_changes'][0]['latest']=='CHANGED_AGAIN'
    assert saved_tracking()=='OLD' and not store.list_records('order_field_change')


def test_local_change_after_preview_invalidates_confirmation(setup):
    plan=send(setup,'recheck').json()
    with store.db(write=True) as conn:
        conn.execute(orders.headers.update().values(sealed=raw.seal({**setup[2],'tracking_number':'EXTERNAL'})))
    assert send(setup,'apply',plan['plan_id']).json()['status']=='failed'
    assert saved_tracking()=='EXTERNAL'


def test_scope_source_version_lease_and_unprepared_apply_are_rejected(setup):
    assert send(setup,'recheck',workspace='other').status_code==404
    assert send(setup,'apply','missing').status_code==409
    import time
    store.save({'id':setup[1]['id'],'lease_until':time.time()+100},'database_resolution')
    assert send(setup,'recheck').status_code==409
    store.save({'id':setup[1]['id'],'lease_until':0},'database_resolution')
    source=store.get('capture','order_capture');source['changed_fields']=['status'];store.save(source,'order_capture')
    assert send(setup,'recheck').status_code==409


def test_unshown_complex_field_or_line_identity_cannot_be_applied(setup):
    setup[2]['payment']={'total_amount':'100','buyer_email':'private'}
    result=send(setup,'recheck').json()
    assert result['status']=='needs_input' and result['can_apply'] is False
    assert 'private' not in str(result)
    assert send(setup,'apply',result['plan_id']).status_code==409
    del setup[2]['payment'];setup[2]['line_items']=[{'id':'102','sku_id':'9'}]
    result=send(setup,'recheck').json()
    assert result['status']=='needs_input' and 'ID 集合' in result['reason']
    assert saved_tracking()=='OLD'


def test_network_failure_has_persisted_status_and_no_secrets(setup,monkeypatch):
    from app.shop_api import ShopError
    async def fetch(*args):raise ShopError('secret token url',failure_code='NETWORK_UNAVAILABLE')
    monkeypatch.setattr(resolution,'fetch_order',fetch)
    result=send(setup,'recheck').json()
    assert result['status']=='failed' and result['error_code']=='NETWORK_UNAVAILABLE'
    assert 'secret' not in str(result) and saved_tracking()=='OLD'
    assert notices.inbox('default')['items'][0]['resolution']['status']=='failed'


def test_legacy_request_plan_actually_generates_preview_and_preserves_note(setup):
    client,event,_=setup
    response=client.post('/api/database/notifications/'+event['id']+'/request',json={
        'source_hash':event['source_hash'],'choice':'request_plan','note':''})
    assert response.status_code==200 and response.json()['resolution']['status']=='ready'
    assert store.get(event['id'],'database_decision_request')['note']==''
    assert saved_tracking()=='OLD'


def test_expired_plan_and_running_capture_cannot_be_applied(setup):
    import time
    plan=send(setup,'recheck').json()
    value=store.get(setup[1]['id'],'database_resolution');value['checked_at']=time.time()-601
    store.save(value,'database_resolution')
    assert send(setup,'apply',plan['plan_id']).status_code==409
    plan=send(setup,'recheck').json()
    cfg=store.get('schedule','capture_schedule');cfg['lease_until']=time.time()+100;store.save(cfg,'capture_schedule')
    assert send(setup,'apply',plan['plan_id']).json()['status']=='failed'
    assert saved_tracking()=='OLD'


def test_apply_resolves_only_matching_decision_alert_and_reports_disabled_schedule(setup):
    for oid in ('10','20'):
        store.save({'id':'alert'+oid,'shop_id':'1','status':'active','code':'ORDER_REVIEW_REQUIRED',
            'detail':{'business_key':{'order_id':oid}}},'capture_sync_alert')
    plan=send(setup,'recheck').json()
    cfg=store.get('schedule','capture_schedule');cfg['enabled']=False;store.save(cfg,'capture_schedule')
    result=send(setup,'apply',plan['plan_id']).json()
    assert result['status']=='applied' and '调度未启用' in result['message']
    assert store.get('alert10','capture_sync_alert')['status']=='resolved'
    assert store.get('alert20','capture_sync_alert')['status']=='active'


def test_custom_note_is_not_silently_treated_as_recheck_and_rule_needs_confirmation(setup):
    client,event,_=setup
    setup[2]['collection_due_time']=200
    note='揽收截止时间， collection_due_time可以变动，不需要询问'
    url='/api/database/notifications/'+event['id']
    reply=client.post(url+'/request',json={'source_hash':event['source_hash'],'choice':'request_plan','note':note})
    assert reply.status_code==200
    r=reply.json();assert r['status']=='awaiting_rule_confirmation' and r['applied'] is False
    assert r['note']==note and r['proposal']['field']=='collection_due_time'
    assert r['resolution']['status']=='ready' and not orders.extra_fields('default','1')
    event=notices.inbox('default')['items'][0]
    assert event['request']['note']==note
    body={'source_hash':event['source_hash'],'request_id':r['request_id']}
    assert client.post(url+'/confirm-rule',headers={'X-Shop-ID':'other'},json=body).status_code==404
    assert client.post(url+'/confirm-rule',json=body).status_code==409
    # A custom rule request becomes part of the same explicit confirmed plan.
    plan=r['resolution']
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='verifying' and result['checks']['data_verified']
    assert orders.extra_fields('default','1')=={'collection_due_time'}
    assert not orders.extra_fields('other','1') and orders.extra_fields('default','2')=={'collection_due_time'}
    from app.order_policy_runtime import acknowledge
    acknowledge('default','1')
    assert send(setup,'verify').json()['verified']
    assert not orders.changes_allowed(orders.headers.name,{'tracking_number':'a'}, {'tracking_number':'b'},['tracking_number'],'default','1')


def test_unknown_or_negative_custom_rules_never_execute(setup):
    client,event,_=setup
    for note in ['collection_due_time不要自动更新','把金额全部改成0','tracking_number可以变动不需要询问']:
        r=client.post('/api/database/notifications/'+event['id']+'/request',json={'source_hash':event['source_hash'],'choice':'custom','note':note}).json()
        assert r['status']=='needs_review' and r['proposal']['type']=='manual' and not r['applied']
        assert not orders.extra_fields('default','1') and saved_tracking()=='OLD'


def test_update_with_opt_in_rule_and_single_update_are_distinct(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    proposals=[r for r in plan['rule_options'] if r['selectable']]
    assert [r['id'] for r in proposals]==['headers:collection_due_time']
    assert not orders.extra_fields('default','1')
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='verifying' and result['adopted_rule_ids']==['headers:collection_due_time']
    assert result['checks']['data_verified'] and result['checks']['rule_saved'] and not result['checks']['rule_loaded']
    assert notices.inbox('default')['pending_count']==1
    from app.order_policy_runtime import acknowledge
    acknowledge('default','1')
    result=send(setup,'verify').json()
    assert result['verified'] and notices.inbox('default')['pending_count']==0
    assert orders.extra_fields('default','1')=={'collection_due_time'}
    assert saved_tracking()=='NEW'
    assert orders.extra_fields('default','2')=={'collection_due_time'}
    assert not orders.extra_fields('other','2')
    assert send(setup,'apply',plan['plan_id']).status_code==409


def test_single_update_does_not_adopt_suggested_rule(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    assert send(setup,'apply',plan['plan_id']).json()['status']=='applied'
    assert not orders.extra_fields('default','1')


def test_existing_fill_rule_is_not_proposed_and_same_values_grouped(setup):
    with store.db(write=True) as conn:
        header=raw.unseal(conn.execute(select(orders.headers.c.sealed)).scalar_one());header['tracking_number']=''
        conn.execute(orders.headers.update().values(sealed=raw.seal(header)))
    setup[2]['line_items'][0]['tracking_number']='NEW'
    plan=send(setup,'recheck').json()
    grouped=[c for c in plan['grouped_changes'] if c['field']=='tracking_number']
    assert len(grouped)==1 and len(grouped[0]['sources'])==2
    rule=next(r for r in plan['rule_options'] if r['id']=='tracking_number')
    assert rule['kind']=='existing' and rule['selectable'] is False


def test_different_new_values_keep_sources_and_block_automatic_resolution(setup):
    setup[2]['line_items'][0]['tracking_number']='DIFFERENT'
    plan=send(setup,'recheck').json()
    grouped=[c for c in plan['grouped_changes'] if c['field']=='tracking_number']
    assert len(grouped)==2 and all(c['inconsistent'] for c in grouped)
    assert plan['can_apply'] is False and plan['status']=='needs_input'
    assert all(c['sources'][0]['label'] for c in grouped)


def test_rule_failure_rolls_back_order_changes(setup,monkeypatch):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    put=store.put
    def fail(conn,kind,*args,**kwargs):
        if kind=='order_update_policy':raise RuntimeError('test failure')
        return put(conn,kind,*args,**kwargs)
    monkeypatch.setattr(store,'put',fail)
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='failed' and saved_tracking()=='OLD'
    assert not orders.extra_fields('default','1') and store.get('capture','order_capture')['status']=='conflict'


def test_unoffered_rule_ids_are_rejected_without_writes(setup):
    plan=send(setup,'recheck').json()
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['tracking_number']).json()
    assert result['status']=='failed' and saved_tracking()=='OLD'
