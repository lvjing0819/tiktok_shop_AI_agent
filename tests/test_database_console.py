import time
import pytest
from fastapi.testclient import TestClient
from app import store,database_console as catalog,database_notifications as notices,model
from app import order_capture as orders,order_ledger as raw
from app.main import app


@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'database.sqlite'))
    monkeypatch.setenv('MODEL_MODE','bailian')
    return TestClient(app)


def seed(workspace,oid):
    with store.db(write=True) as conn:
        conn.execute(orders.headers.insert().values(workspace=workspace,shop_id='1',order_id=oid,create_time=1,status='COMPLETED',sealed='secret-body-not-to-read',content_hash='hash',observed_at=17))


def test_catalog_uses_real_schema_counts_and_workspace_scope(client):
    seed('default','1');seed('other','2');seed('other','3')
    reply=client.get('/api/database/catalog');assert reply.status_code==200
    body=reply.json();table=next(t for t in body['tables'] if t['name']==orders.headers.name)
    assert table['row_count']==1 and table['updated_at']==17
    assert table['primary_key']==['workspace','shop_id','order_id']
    assert table['column_count']==len(table['columns'])
    assert 'secret-body-not-to-read' not in reply.text
    other=client.get('/api/database/catalog',headers={'X-Shop-ID':'other'}).json()
    assert next(t for t in other['tables'] if t['name']==orders.headers.name)['row_count']==2


def test_catalog_does_not_accept_sql_or_expose_payload_values(client):
    store.save({'id':'secret','access_token':'never-return-this'},'authorization')
    value=catalog.catalog('default')
    assert 'never-return-this' not in str(value)
    assert client.post('/api/database/analyze',json={'question':'explain','sql':'DROP TABLE records_v2'}).status_code==422


def test_inbox_unifies_current_real_sources_without_faking_resolution(client):
    store.save({'id':'order','status':'conflict','changed_fields':['tracking_number'],'business_key':{'order_id':'1'},'shop_id':'1'},'order_capture')
    store.save({'id':'review','title':'证据不足','message':'任务没有交付物','run_id':'run','action_required':True},'agent_notification')
    body=client.get('/api/database/notifications').json()
    assert body['pending_count']==2 and {r['category'] for r in body['items']}=={'sync','review'}
    event=next(v for v in body['items'] if v['category']=='sync')
    reply=client.post('/api/database/notifications/'+event['id']+'/request',json={'source_hash':event['source_hash'],'choice':'keep','note':'保留现有单号'})
    assert reply.status_code==200 and reply.json()['applied'] is False
    assert store.get('order','order_capture')['status']=='conflict'
    assert client.get('/api/database/notifications').json()['pending_count']==2


def test_stale_or_cross_workspace_decision_is_rejected(client):
    store.save({'id':'one','status':'conflict','changed_fields':['status']},'order_capture')
    value=notices.inbox('default')['items'][0]
    path='/api/database/notifications/'+value['id']+'/request'
    body={'source_hash':value['source_hash'],'choice':'request_plan','note':''}
    assert client.post(path,headers={'X-Shop-ID':'other'},json=body).status_code==404
    item=store.get('one','order_capture');item['status']='completed';store.save(item,'order_capture')
    assert client.post(path,json=body).status_code==409


def test_data_assistant_uses_metadata_only_without_history_or_business_writes(client,monkeypatch):
    seed('default','1');messages=[]
    def answer(value,*args):
        messages.extend(value);return {'content':'订单表一行一笔订单，字段包括订单ID。'}
    monkeypatch.setattr(model,'message',answer)
    reply=client.post('/api/database/analyze',json={'question':'解释该表','table':orders.headers.name})
    assert reply.status_code==200 and reply.json()['executed_changes'] is False
    assert 'secret-body-not-to-read' not in str(messages)
    assert reply.json()['sources']==[orders.headers.name]


def test_data_assistant_rejects_unknown_tables_and_offline_mock(client,monkeypatch):
    assert client.post('/api/database/analyze',json={'question':'x','table':'not_a_table'}).status_code==404
    monkeypatch.setenv('MODEL_MODE','demo')
    assert client.post('/api/database/analyze',json={'question':'x'}).status_code==409


def test_agent_registry_has_read_only_catalog_tool(client):
    from app import harness
    tool=harness.registry().get('database.catalog','product')
    assert tool.effect=='read'


def test_failure_explains_network_and_schedule_without_decision(client):
    store.save({'id':'s','shop_id':'1','kind':'finance','enabled':True,'status':'failed','next_at':200,'last_clean_at':100},'capture_schedule')
    store.save({'id':'f','shop_id':'1','status':'retry','error_info':{'code':'NETWORK_UNAVAILABLE'}},'finance_capture')
    store.save({'id':'a','shop_id':'1','kind':'finance','code':'CAPTURE_FAILED','status':'active','detail':{}},'capture_sync_alert')
    event=client.get('/api/database/notifications').json()['items'][0]
    assert event['requires_decision'] is False
    assert event['error_code']=='NETWORK_UNAVAILABLE' and '无法连接平台' in event['cause']
    assert event['next_at']==200 and event['last_success_at']==100
    assert '等待下一同步周期' in event['retry_status']
    assert client.post('/api/database/notifications/'+event['id']+'/request',json={
        'source_hash':event['source_hash'],'choice':'keep','note':''}).status_code==409


def test_order_conflict_deduplicates_scheduler_alert_and_preserves_evidence(client,monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    evidence=raw.seal({'before':{'tracking_number':'OLD','status':'AWAITING_SHIPMENT','buyer_email':'private'},
                       'after':{'tracking_number':'NEW','status':'DELIVERED','buyer_email':'private-new'}})
    store.save({'id':'order','shop_id':'1','table':orders.headers.name,'status':'conflict',
        'changed_fields':['tracking_number','status','buyer_email'],'sealed_conflict':evidence},'order_capture')
    store.save({'id':'a','shop_id':'1','kind':'orders','code':'ORDER_REVIEW_REQUIRED','status':'active'},'capture_sync_alert')
    body=client.get('/api/database/notifications').json()
    assert body['pending_count']==1
    event=body['items'][0];rows={r['field']:r for r in event['comparison']}
    assert rows['tracking_number']['before']=='OLD' and rows['tracking_number']['after']=='NEW'
    assert rows['tracking_number']['policy']=='尚未核验'
    assert rows['status']['policy']=='尚未核验'
    assert rows['buyer_email']['after_known'] is True and rows['buyer_email']['after']=='已脱敏'
    assert 'private' not in str(body) and evidence not in str(body)
    assert notices.inbox('other')['items']==[]


def test_legacy_conflict_marks_missing_new_value_without_fabrication(client):
    store.save({'id':'order','shop_id':'1','status':'conflict','changed_fields':['collection_due_time']},'order_capture')
    row=notices.inbox('default')['items'][0]['comparison'][0]
    assert row['label']=='揽收截止时间'
    assert row['before_known'] is False and row['after_known'] is False
    assert row['policy']=='尚未核验'


def test_rules_endpoint_returns_verified_policy_not_field_catalog(client):
    from app import database_update_rules as policy
    with store.db(write=True) as conn:
        policy.register(conn, 'default')
    result = client.get('/api/database/rules').json()['database_update_rules']
    assert result['registered'] and result['version']==policy.RULES['version']
    assert 'database_update_rules' not in client.get('/api/database/field-catalog').json()
