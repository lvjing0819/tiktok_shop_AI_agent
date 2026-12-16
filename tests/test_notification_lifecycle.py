import asyncio
import time
import pytest
from sqlalchemy import select
from test_database_resolution import setup,send,saved_tracking
from app import store,order_capture as orders,order_ledger as raw,database_resolution as resolution,database_notifications as notices
from app.order_policy_runtime import acknowledge,listing,policy_id,runtime_id


def test_unrelated_api_and_local_fields_do_not_invalidate_or_get_overwritten(setup):
    plan=send(setup,'recheck').json()
    setup[2]['update_time']=999
    setup[2]['unrelated_platform_field']='new'
    with store.db(write=True) as conn:
        old=raw.unseal(conn.execute(select(orders.headers.c.sealed)).scalar_one())
        conn.execute(orders.headers.update().values(sealed=raw.seal({**old,'status':'DELIVERED'}),status='DELIVERED'))
    result=send(setup,'apply',plan['plan_id']).json()
    assert result['verified'] and saved_tracking()=='NEW'
    with store.db() as conn:
        saved=raw.unseal(conn.execute(select(orders.headers.c.sealed)).scalar_one())
    assert saved['status']=='DELIVERED' and 'unrelated_platform_field' not in saved
    assert 'update_time' not in saved


def test_verified_success_is_immutable_history_and_recurrence_is_new_pending(setup):
    plan=send(setup,'recheck').json();result=send(setup,'apply',plan['plan_id']).json()
    assert result['verified'] and result['checks']['data_verified']
    inbox=notices.inbox('default');assert inbox['pending_count']==0
    history=inbox['items'][0];snapshot=str(history)
    assert history['terminal'] and history['actions']==[] and history['origin_id']==setup[1]['id']
    assert len(history['attempts'])==2
    current=store.get('capture','order_capture')
    current.update(status='conflict',changed_fields=['tracking_number'],business_key={'shop_id':'1','order_id':'20'},started_at=time.time())
    store.save(current,'order_capture')
    new=notices.inbox('default')
    assert new['pending_count']==1
    active=next(r for r in new['items'] if r['active'])
    assert active['business_key']['order_id']=='20' and active['observation']['previous_event_id']==history['id']
    assert str(next(r for r in new['items'] if r['id']==history['id']))==snapshot


def test_repeated_observation_updates_one_card_but_polling_does_not_increment(setup):
    first=notices.inbox('default')['items'][0]
    again=notices.inbox('default')['items'][0]
    assert first['id']==again['id'] and again['observation']['count']==1
    source=store.get('capture','order_capture');source['started_at']=time.time();store.save(source,'order_capture')
    event=notices.inbox('default')['items'][0]
    assert event['id']==first['id'] and event['observation']['count']==2


def test_ignore_only_exact_change_preserves_data_and_different_value_conflicts(setup):
    plan=send(setup,'recheck').json()
    result=send(setup,'ignore',plan['plan_id']).json()
    assert result['status']=='ignored' and result['verified'] and saved_tracking()=='OLD'
    assert notices.inbox('default')['pending_count']==0
    with store.db(write=True) as conn:
        assert not orders.persist(conn,'default','1',setup[2])
    assert saved_tracking()=='OLD'
    fresh={**setup[2],'tracking_number':'DIFFERENT'}
    with pytest.raises(raw.IdentityConflict),store.db(write=True) as conn:orders.persist(conn,'default','1',fresh)
    assert not store.list_records('order_field_change')


def test_temporary_keep_does_not_archive_or_ignore(setup):
    client,event,_=setup
    r=client.post('/api/database/notifications/'+event['id']+'/request',json={'source_hash':event['source_hash'],'choice':'keep','note':''})
    assert r.status_code==200 and not r.json()['applied']
    assert notices.inbox('default')['pending_count']==1
    assert not store.list_records('order_ignored_change')


def test_rule_save_waits_for_consumer_ack_and_finishes_without_open_page(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='verifying' and not result.get('verified')
    assert saved_tracking()=='NEW' and not result['checks']['rule_loaded']
    assert not store.list_records('database_notice_archive')
    assert send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).status_code==409
    state=store.get(event_id:=setup[1]['id'],'database_resolution');state['committed_at']=time.time()-301;store.save(state,'database_resolution')
    warning=send(setup,'verify').json();assert warning['status']=='partial' and '规则尚未' in warning['message']
    # The sync entry point (not the notification verifier) performs acknowledgement.
    source=store.get('capture','order_capture');source['id']=orders.source.key('order_capture_v1','default','1');store.save(source,'order_capture')
    asyncio.run(orders.sync('default','1',now=200))
    ack=store.get(runtime_id('1'),'order_policy_runtime');assert ack['loaded']
    from app.database_notification_verifier import tick
    tick('default')
    finished=store.get(event_id,'database_resolution')
    assert finished['verified'] and finished['checks']['rule_loaded']
    assert len(store.list_records('order_field_change'))==1
    assert len(store.list_records('database_notice_archive'))==1


def test_post_commit_verification_failure_retries_checks_not_writes(setup,monkeypatch):
    plan=send(setup,'recheck').json()
    original=resolution.records;calls=0
    def records(*args):
        nonlocal calls
        calls+=1
        if calls==2:raise ValueError('模拟回读故障')
        return original(*args)
    monkeypatch.setattr(resolution,'records',records)
    result=send(setup,'apply',plan['plan_id']).json()
    assert result['status']=='partial' and result['writes_committed'] and saved_tracking()=='NEW'
    assert notices.inbox('default')['pending_count']==1
    monkeypatch.setattr(resolution,'records',original)
    result=send(setup,'verify').json()
    assert result['verified'] and len(store.list_records('order_field_change'))==1
    history=store.list_records('database_notice_archive')[0]
    assert len(history['attempts'])==3


def test_rule_version_conflict_does_not_silently_reenable_it(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    from app.order_policy_runtime import save_policy
    with store.db(write=True) as conn:
        save_policy(conn,'default','1',{'collection_due_time'},'another-user')
        save_policy(conn,'default','1',set(),'another-user-disable')
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='failed' and '规则版本' in result['message']
    assert saved_tracking()=='OLD' and not orders.extra_fields('default','1')


def test_disable_preserves_versions_and_requires_runtime_confirmation(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time'])
    acknowledge('default','1');assert send(setup,'verify').json()['verified']
    row=listing('default')['items'][0]
    assert row['runtime_status']=='loaded' and row['hit_count']==0
    changed={**setup[2],'collection_due_time':300}
    with store.db(write=True) as conn:orders.persist(conn,'default','1',changed)
    assert listing('default')['items'][0]['hit_count']==1
    client=setup[0]
    reply=client.post('/api/database/rules/'+row['id']+'/disable',json={'version':row['version']})
    assert reply.status_code==200
    assert len(store.list_records('order_policy_version'))==2
    assert listing('default')['items'][0]['runtime_status']=='waiting'
    acknowledge('default','1')
    assert listing('default')['items'][0]['runtime_status']=='loaded'
    with pytest.raises(raw.IdentityConflict),store.db(write=True) as conn:orders.persist(conn,'default','1',{**changed,'collection_due_time':400})


def test_waiting_rule_can_be_explicitly_cancelled_without_reapplying_data(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time'])
    result=send(setup,'cancel_rule').json()
    assert result['status']=='verifying' and not orders.extra_fields('default','1')
    assert result['checks']['data_verified'] and result['checks']['rule_cancelled']
    acknowledge('default','1')
    result=send(setup,'verify').json()
    assert result['verified'] and result['checks']['rule_loaded'] and not result['adopted_rule_ids']
    assert saved_tracking()=='NEW' and len(store.list_records('order_field_change'))==1
    assert notices.inbox('default')['pending_count']==0


def test_legacy_applied_record_must_be_verified_before_archiving(setup):
    plan=send(setup,'recheck').json()
    send(setup,'apply',plan['plan_id'])
    # Simulate the old implementation's committed-but-unverified outcome.
    state=store.get(setup[1]['id'],'database_resolution')
    for field in ['verified','writes_committed','sealed_effect','event_context','checks']:
        state.pop(field,None)
    store.save(state,'database_resolution')
    with store.db(write=True) as conn:
        for archive in store.list_records('database_notice_archive'):
            store.remove(archive['id'],'database_notice_archive','default',conn)
    inbox=notices.inbox('default')
    assert inbox['pending_count']==1 and 'verify' in inbox['items'][0]['actions']
    result=send(setup,'verify').json()
    assert result['verified'] and len(store.list_records('order_field_change'))==1


def test_reencrypted_identical_evidence_does_not_invalidate_decision(setup):
    evidence={'before':{'tracking_number':'OLD'},'after':{'tracking_number':'NEW'}}
    source=store.get('capture','order_capture');source['sealed_conflict']=raw.seal(evidence);store.save(source,'order_capture')
    event=notices.inbox('default')['items'][0];setup[1].update(event)
    plan=send(setup,'recheck').json()
    source['sealed_conflict']=raw.seal(evidence);source['updated_at']=time.time();store.save(source,'order_capture')
    result=send(setup,'apply',plan['plan_id']).json()
    assert result['verified'] and saved_tracking()=='NEW'


def test_consumer_reports_load_failure_keeps_warning_and_pending(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    from app.order_policy_runtime import CONSUMER
    store.save({'id':runtime_id('1'),'shop_id':'1','version':result['checks']['rule_version'],'loaded':False,'consumer':CONSUMER,'check_revision':__import__('app.completion_review',fromlist=['checksum']).checksum(__import__('app.order_evidence',fromlist=['REGISTRY']).REGISTRY)},'order_policy_runtime')
    result=send(setup,'verify').json()
    assert result['status']=='partial' and '加载失败' in result['message']
    assert notices.inbox('default')['pending_count']==1 and not store.list_records('database_notice_archive')


def test_recurrence_attempts_and_custom_notes_do_not_bleed_into_next_event(setup):
    first=send(setup,'recheck').json();send(setup,'apply',first['plan_id'])
    first_archive=notices.inbox('default')['items'][0]
    source=store.get('capture','order_capture');source.update(status='conflict',changed_fields=['tracking_number'],started_at=time.time(),business_key={'order_id':'10','shop_id':'1'})
    store.save(source,'order_capture');setup[2]['tracking_number']='NEXT'
    active=next(r for r in notices.inbox('default')['items'] if r['active']);setup[1].update(active)
    assert active['attempts']==[] and active.get('request') is None
    second=send(setup,'recheck').json();send(setup,'apply',second['plan_id'])
    histories=[r for r in notices.inbox('default')['items'] if not r['active']]
    assert len(histories)==2 and all(len(r['attempts'])==2 for r in histories)
    assert len({r['resolution']['event_generation'] for r in histories})==2
    assert any(r['id']==first_archive['id'] for r in histories)


def test_approved_sku_image_change_uses_latest_value_and_does_not_block_new_rule(setup):
    original='https://cdn.example/item.jpg?idc=old'
    with store.db(write=True) as conn:
        line=raw.unseal(conn.execute(select(orders.items.c.sealed)).scalar_one());line['sku_image']=original
        conn.execute(orders.items.update().values(sealed=raw.seal(line)))
    setup[2]['line_items'][0]['sku_image']='https://cdn.example/item.jpg?idc=my3'
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json()
    setup[2]['line_items'][0]['sku_image']='https://cdn.example/item.jpg?idc=my2'
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='verifying' and result['writes_committed'] and 'sku_image' in result['auto_updated_fields']
    with store.db() as conn:
        line=raw.unseal(conn.execute(select(orders.items.c.sealed)).scalar_one())
    assert line['sku_image'].endswith('my2')
    acknowledge('default','1');result=send(setup,'verify').json()
    assert result['verified'] and orders.extra_fields('default','1')=={'collection_due_time'}


def test_newly_proposed_field_still_needs_confirmation_if_changed(setup):
    setup[2]['collection_due_time']=200
    plan=send(setup,'recheck').json();setup[2]['collection_due_time']=300
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=['headers:collection_due_time']).json()
    assert result['status']=='failed' and not result['writes_committed']
    assert result['next_step']['action']=='recheck'
    assert result['execution_outcome']=={'data':'not_written','rules':'not_added'}
    assert not orders.extra_fields('default','1') and saved_tracking()=='OLD'


def test_auto_tracking_fill_never_allows_replacing_a_current_nonempty_value(setup):
    with store.db(write=True) as conn:
        header=raw.unseal(conn.execute(select(orders.headers.c.sealed)).scalar_one());header['tracking_number']=''
        conn.execute(orders.headers.update().values(sealed=raw.seal(header)))
    plan=send(setup,'recheck').json()
    with store.db(write=True) as conn:
        header['tracking_number']='OTHER';conn.execute(orders.headers.update().values(sealed=raw.seal(header)))
    result=send(setup,'apply',plan['plan_id']).json()
    assert result['status']=='failed' and saved_tracking()=='OTHER'


def test_reused_capture_network_retry_does_not_reopen_a_verified_order_decision(setup):
    plan=send(setup,'recheck').json();done=send(setup,'apply',plan['plan_id']).json()
    assert done['verified']
    history=notices.inbox('default')['items'];frozen=str(history)
    capture=store.get('capture','order_capture')
    capture.update(status='retry',business_key=None,changed_fields=None,table=None,sealed_conflict=None,
                   error_info={'code':'NETWORK_UNAVAILABLE'})
    store.save(capture,'order_capture')
    store.save({'id':'network','kind':'orders','shop_id':'1','status':'active','code':'CAPTURE_FAILED'},'capture_sync_alert')
    store.save({'id':setup[1]['id'],'source_hash':'old','choice':'keep','created_at':1},'database_decision_request')
    result=notices.inbox('default')
    assert not any(e['active'] and e['source_kind']=='order_capture' for e in result['items'])
    assert str([e for e in result['items'] if not e['active']])==frozen
    alert=next(e for e in result['items'] if e['active'])
    assert alert['source_kind']=='capture_sync_alert' and alert['requires_decision'] is False
    assert alert['error_code']=='NETWORK_UNAVAILABLE'


def test_unverified_committed_result_remains_pending_after_capture_identity_is_cleared(setup,monkeypatch):
    from app import database_notification_verifier
    plan=send(setup,'recheck').json()
    state=store.get(setup[1]['id'],'database_resolution')
    state.update(status='verifying',writes_committed=True,verified=False)
    store.save(state,'database_resolution')
    capture=store.get('capture','order_capture')
    capture.update(status='retry',business_key=None,changed_fields=None,table=None,sealed_conflict=None)
    store.save(capture,'order_capture')
    monkeypatch.setattr(database_notification_verifier,'tick',lambda workspace:None)
    result=notices.inbox('default')
    event=next(e for e in result['items'] if e['active'] and e['source_kind']=='order_capture')
    assert event['business_key']['order_id']==state['order_id']
    assert event['resolution']['plan_id']==plan['plan_id']
    assert event['actions']==['verify']
