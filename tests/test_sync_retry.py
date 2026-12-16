import time
from app import store,capture_scheduler,database_notifications
from app.capture_scheduler_routes import request_version
from test_database_console import client


def seed(cfg=None):
    record={'id':'s','shop_id':'1','kind':'finance','status':'failed','enabled':True,'next_at':time.time()+3600,'cycle_at':42,'attempts':2,'cursor':123,**(cfg or {})}
    store.save(record,'capture_schedule')
    store.save({'id':'service','enabled':True,'heartbeat_at':time.time(),'progress_protocol':'retry-progress-v1'},'capture_service',capture_scheduler.SYSTEM)
    return record


def request(client,cfg,workspace=None):
    return client.post('/api/database-sync/retry',headers={'X-Shop-ID':workspace} if workspace else {},json={'schedule_id':cfg['id'],'version':request_version(cfg)})


def test_retry_reschedules_existing_job_without_resetting_checkpoint_or_creating_work(client):
    cfg=seed();result=request(client,cfg)
    assert result.status_code==200 and result.json()['status']=='scheduled'
    saved=store.get('s','capture_schedule')
    assert saved['status']=='retry' and saved['next_at']<=time.time()
    assert all(saved[k]==v for k,v in cfg.items() if k not in ('status','next_at'))
    assert store.list_records('finance_capture')==[] and store.list_records('order_update_policy')==[]
    assert request(client,cfg).status_code==409
    before=dict(saved);repeat=request(client,saved)
    assert repeat.json()['status']=='queued' and store.get('s','capture_schedule')==before
    assert repeat.json()['request_id']==result.json()['request_id']
    assert len(store.list_records('capture_retry_request'))==1


def test_retry_protects_workspace_state_and_disabled_or_blocked_schedules(client):
    for extra in ({'enabled':False},{'status':'blocked'},{'kind':'arbitrary'}):
        cfg=seed(extra);assert request(client,cfg).status_code==409;assert store.get('s','capture_schedule')==cfg
    cfg=seed();assert request(client,cfg,'other').status_code==404
    assert client.post('/api/database-sync/retry',json={'schedule_id':'s','version':'bad'}).status_code==409
    assert client.post('/api/database-sync/retry',json={'schedule_id':'s','version':request_version(cfg),'command':'bad'}).status_code==422


def test_running_and_queued_are_not_reported_as_success_and_offline_service_does_not_restart(client):
    cfg=seed({'status':'running','lease_until':time.time()+60});assert request(client,cfg).json()['status']=='running';assert store.get('s','capture_schedule')==cfg
    cfg=seed({'next_at':time.time()-1});assert request(client,cfg).json()['status']=='queued';assert all(store.get('s','capture_schedule')[k]==v for k,v in cfg.items())
    store.save({'id':'service','enabled':False,'heartbeat_at':0},'capture_service',capture_scheduler.SYSTEM)
    before=store.get('s','capture_schedule');assert request(client,before).status_code==409 and store.get('s','capture_schedule')==before


def test_failure_explains_waiting_for_another_finance_job_and_offers_version_bound_retry(client):
    cfg=seed({'next_at':time.time()-1})
    store.save({'id':'other','shop_id':'2','kind':'finance','status':'running','lease_until':time.time()+60,'next_at':time.time()},'capture_schedule')
    store.save({'id':'cap','shop_id':'1','status':'retry','started_at':1,'error_info':{'code':'NETWORK_UNAVAILABLE'}},'finance_capture')
    alert={'id':'a','shop_id':'1','kind':'finance','code':'CAPTURE_FAILED','status':'active'}
    before=store.get('s','capture_schedule');info=database_notifications.explain('default','capture_sync_alert',alert,True)
    assert info['error_code']=='NETWORK_UNAVAILABLE' and '排队' in info['retry_status']
    assert info['retry_request']=={'schedule_id':'s','version':request_version(cfg)}
    assert store.get('s','capture_schedule')==before
    assert database_notifications.explain('default','capture_sync_alert',alert,False)['retry_request'] is None


def cap(status='running',**extra):
    from app.analytics_sources import key
    row={'id':key('finance_capture_v1','default','1'),'shop_id':'1','run_id':'run',
         'status':status,'phase':'orders','started_at':time.time(),**extra}
    store.save(row,'finance_capture');return row


def test_progress_is_readonly_scoped_and_keeps_success_distinct_from_check_time(client):
    cfg=seed({'last_clean_at':10});cap('retry',error_info={'code':'NETWORK_UNAVAILABLE'})
    before=store.get('s','capture_schedule')
    info=client.get('/api/database-sync/progress?shop_id=1&kind=finance').json()
    assert not info['is_syncing'] and info['last_success_at']==10 and info['checked_at']>10
    assert info['failure']['code']=='NETWORK_UNAVAILABLE' and info['next_at']==cfg['next_at']
    assert store.get('s','capture_schedule')==before and store.list_records('capture_retry_request')==[]
    assert client.get('/api/database-sync/progress?shop_id=1&kind=finance',headers={'X-Shop-ID':'other'}).status_code==404
    assert client.get('/api/database-sync/progress?shop_id=1&kind=arbitrary').status_code==422


def test_retry_tracks_queue_claim_committed_progress_and_verified_finish(client):
    cfg=seed({'last_clean_at':10});c=cap('completed',finished_at=1)
    result=request(client,cfg).json();rid=result['request_id']
    assert store.get(rid,'capture_retry_request')['status']=='queued'
    now=time.time();workspace,claimed=capture_scheduler.claim('finance','tester',{('default','s')},now)
    cap('running')
    for i,status in enumerate(('completed','completed','retry','queued')):
        store.save({'id':str(i),'run_id':'run','shop_id':'1','status':status,'token':'secret'},'finance_order_job')
    store.save({'id':'foreign','run_id':'another','shop_id':'1','status':'completed'},'finance_order_job')
    info=client.get('/api/database-sync/progress?shop_id=1&kind=finance').json()
    assert info['is_syncing'] and info['request']['id']==rid and info['request']['status']=='running'
    assert info['progress']['completed']==2 and info['progress']['total']==4 and info['progress']['failed']==1
    assert info['last_success_at']==10 and 'secret' not in str(info) and 'token' not in str(info)
    cap('completed',finished_at=now+1,to_time=now+1)
    assert capture_scheduler.finish(workspace,claimed,0,now+2)
    info=client.get('/api/database-sync/progress?shop_id=1&kind=finance').json()
    assert info['request']['status']=='succeeded' and info['last_success_at']==now+2 and not info['is_syncing']
    frozen=store.get(rid,'capture_retry_request')
    later=store.get('s','capture_schedule');later.update(status='running',attempt_started_at=now+3,lease_until=now+20)
    store.save(later,'capture_schedule')
    assert store.get(rid,'capture_retry_request')==frozen


def test_failure_and_reviews_are_never_success_and_child_failure_is_explained(client):
    cfg=seed({'attempts':0});rid=request(client,cfg).json()['request_id']
    now=time.time();workspace,claimed=capture_scheduler.claim('finance','tester',{('default','s')},now)
    cap('retry')
    store.save({'id':'job','shop_id':'1','run_id':'run','status':'retry','error_info':{'code':'NETWORK_UNAVAILABLE'}},'finance_order_job')
    capture_scheduler.finish(workspace,claimed,2,now+1)
    info=client.get('/api/database-sync/progress?shop_id=1&kind=finance').json()
    assert info['request']['status']=='failed' and info['request']['failure']['code']=='NETWORK_UNAVAILABLE'
    assert info['last_success_at'] is None and info['next_at']>now
    # The failed receipt is immutable; a later automatic success is another attempt.
    frozen=store.get(rid,'capture_retry_request')
    workspace,later=capture_scheduler.claim('finance','tester',{('default','s')},now+301)
    cap('completed_with_reviews',finished_at=now+302,to_time=now+302)
    capture_scheduler.finish(workspace,later,0,now+303)
    assert store.get(rid,'capture_retry_request')==frozen and store.get('s','capture_schedule')['status']=='attention'


def test_stale_completed_capture_cannot_mark_manual_retry_as_succeeded(client):
    cfg=seed();rid=request(client,cfg).json()['request_id'];now=time.time()
    workspace,claimed=capture_scheduler.claim('finance','tester',{('default','s')},now)
    cap('completed',finished_at=1,to_time=1)
    capture_scheduler.finish(workspace,claimed,0,now+1)
    assert store.get(rid,'capture_retry_request')['status']=='failed'


def test_new_retry_requires_progress_capable_service_and_expired_run_is_unknown(client):
    cfg=seed();store.save({'id':'service','enabled':True,'heartbeat_at':time.time()},'capture_service',capture_scheduler.SYSTEM)
    assert request(client,cfg).status_code==409 and store.list_records('capture_retry_request')==[]
    seed({'status':'running','lease_until':1});cap('running')
    info=client.get('/api/database-sync/progress?shop_id=1&kind=finance').json()
    assert info['is_syncing'] is None and info['state']=='unknown'


def test_clean_retry_archives_the_matching_alert_with_a_frozen_result(client):
    cfg=seed();cap('retry',error_info={'code':'NETWORK_UNAVAILABLE'})
    store.save({'id':'alarm','schedule_id':'s','shop_id':'1','kind':'finance','code':'CAPTURE_FAILED',
                'status':'active','created_at':time.time()-10},'capture_sync_alert')
    original=next(n for n in client.get('/api/database/notifications').json()['items'] if n['source_kind']=='capture_sync_alert')
    rid=request(client,cfg).json()['request_id'];now=time.time()
    workspace,claimed=capture_scheduler.claim('finance','tester',{('default','s')},now)
    cap('completed',phase='done',finished_at=now+1,to_time=now+1)
    capture_scheduler.finish(workspace,claimed,0,now+2)
    history=next(n for n in client.get('/api/database/notifications').json()['items'] if n.get('origin_id')==original['id'])
    assert not history['active'] and history['actions']==[]
    assert history['sync_retry_result']['id']==rid and history['sync_retry_result']['status']=='succeeded'
    frozen=history['sync_retry_result']
    newer=store.get('s','capture_schedule');newer.update(status='running',last_clean_at=now+100)
    store.save(newer,'capture_schedule')
    history=next(n for n in client.get('/api/database/notifications').json()['items'] if n.get('origin_id')==original['id'])
    assert history['sync_retry_result']==frozen
