import copy,json,time
from contextlib import contextmanager
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from app import store,order_capture as orders,order_ledger as raw,order_policy_runtime as runtime,field_rules,field_catalog as catalog
from app import database_change_plan as planner,database_notifications as notices,database_resolution as resolution,order_evidence as evidence,completion_review as cr

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'db.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    monkeypatch.setenv('AUDIT_INTEGRITY_DIR',str(tmp_path/'audit'))


def example():
    return {'id':'1','create_time':100,'status':'CANCELLED','cancel_time':100,'cancel_reason':'unchanged reason',
        'cancellation_initiator':'BUYER','recipient_address':{'full_address':'PRIVATE-ADDRESS'},'line_items':[{'id':'11','sku_id':'101'}]}


def context_pair():
    old=example();new=copy.deepcopy(old);new['cancel_time']=200
    return old,new


def save_rule():
    _,new=context_pair()
    rule=field_rules.propose(catalog.ORDER,['cancel_time'],new,{'status':'CANCELLED','cancellation_initiator':'BUYER'})
    with store.db(write=True) as c:runtime.save_policy(c,'w','10',[],'explicit',rules=[rule])
    return rule


def conflict(old,new):
    with store.db(write=True) as c:orders.persist(c,'w','10',old)
    try:
        with store.db(write=True) as c:orders.persist(c,'w','10',new)
    except raw.IdentityConflict as exc:
        state={'id':'capture','shop_id':'10','status':'conflict','table':exc.table,'business_key':exc.key,'changed_fields':exc.fields,
            'sealed_conflict':exc.sealed_conflict,'sealed_context':exc.sealed_context}
        store.save(state,'order_capture','w');return state
    raise AssertionError('fixture must create a real unapproved conflict')


def test_complete_conflict_context_is_encrypted_and_bound_to_record():
    old,new=context_pair();state=conflict(old,new)
    full=evidence.record_contexts(state)[(catalog.ORDER,None)]
    assert full['after']['cancel_reason']=='unchanged reason'
    assert 'PRIVATE-ADDRESS' not in state['sealed_context']
    tampered={**state,'business_key':{'shop_id':'10','order_id':'2'}}
    assert evidence.record_contexts(tampered) is None
    assert evidence.record_contexts(state,'other') is None
    assert evidence.record_contexts(state,'w') is not None


def test_partial_old_event_is_not_mislabeled_as_business_rejection():
    old,new=context_pair();state=conflict(old,new);state.pop('sealed_context')
    rows=notices.comparison('w',state)
    assert rows[0]['policy']=='尚未核验'
    assert rows[0]['evidence_check']['status']=='missing_evidence'
    opts=planner.rules(planner.group_changes(rows),'10','w')
    assert not opts[0]['selectable'] and '完整前后记录' in opts[0]['summary']


def test_initial_notification_checks_full_context_not_only_changed_cancel_time():
    old,new=context_pair();state=conflict(old,new);save_rule()
    rows=notices.comparison('w',state)
    assert rows[0]['policy']=='已批准自动更新'
    assert rows[0]['evidence_check']['missing']==[]


def test_rechecked_full_context_survives_inbox_rerender_and_does_not_leak_address():
    old,new=context_pair();state=conflict(old,new);save_rule()
    with store.db() as c:before=resolution.records(c,'w','10','1')
    after,changes,okay,_=resolution.build_plan(before,new,'w','10')
    assert okay and changes[0]['policy']=='已批准自动更新'
    identity=cr.checksum(['order_capture',state['id']])
    store.save({'id':identity,'status':'ready','source_hash':resolution.source_hash(state),'changes':changes,
        'policy_scope':'workspace','policy_scope_protocol':'common-evidence-v1','can_apply':True,'sealed_plan':raw.seal({'before':before,'after':after}),
        'rule_options':planner.rules(planner.group_changes(changes),'10','w',contexts=evidence.contexts_from_records(before,after))},'database_resolution','w')
    event=next(v for v in notices.inbox('w')['items'] if v['source_kind']=='order_capture')
    assert event['grouped_comparison'][0]['policy']=='已批准自动更新'
    assert 'PRIVATE-ADDRESS' not in json.dumps(event)


def test_rule_proposal_gets_unchanged_cancel_fields_from_full_api_record():
    old,new=context_pair();state=conflict(old,new)
    rows=notices.comparison('w',state)
    opts=planner.rules(planner.group_changes(rows),'10','w',contexts=evidence.record_contexts(state))
    assert opts[0]['selectable'] and opts[0]['shop_id']=='ALL' and opts[0]['scope']=='workspace'
    assert set(opts[0]['definition']['fields'])==evidence.CANCEL


def test_capability_ack_has_complete_requirements_and_is_not_business_evidence():
    save_rule();runtime.acknowledge('w','10')
    ack=store.get(runtime.runtime_id('10',workspace='w'),'order_policy_runtime','w')
    assert ack['loaded'] and ack['business_evidence'] is False and ack['check_type']=='synthetic_capability_test'


def test_missing_and_explicit_null_are_distinct_and_identity_change_fails():
    old=example();new=copy.deepcopy(old);new.pop('cancel_time')
    missing=evidence.inspect(catalog.ORDER,old,new,['cancel_time'])
    assert missing['status']=='missing_evidence' and 'cancel_time' in [v['field'] for v in missing['missing']]
    new['cancel_time']=None
    assert evidence.inspect(catalog.ORDER,old,new,['cancel_time'])['status']=='evidence_complete'
    new['id']='2';assert evidence.inspect(catalog.ORDER,old,new,['cancel_time'])['status']=='identity_conflict'


def test_rule_required_guards_are_declared_in_one_registry_and_missing_is_visible():
    rule=save_rule();old,new=context_pair();new.pop('cancellation_initiator')
    check=orders.evaluate_change(catalog.ORDER,old,new,['cancel_time'],'w','10')
    assert check['status']=='missing_evidence' and not check['allowed']
    assert 'cancellation_initiator' in check['required_fields']
    assert '取消发起方' in check['message']


def test_all_shops_share_policy_and_workspace_is_still_isolated():
    save_rule();old,new=context_pair()
    assert runtime.policy_id('10')==runtime.policy_id('20')
    assert orders.changes_allowed(catalog.ORDER,old,new,['cancel_time'],'w','20')
    assert not orders.changes_allowed(catalog.ORDER,old,new,['cancel_time'],'other','20')


def test_legacy_shop_rules_are_preserved_as_candidates_not_auto_merged():
    rule=field_rules.propose(catalog.ORDER,['paid_time'],{'paid_time':100})
    original={'id':runtime.legacy_policy_id('10'),'shop_id':'10','fields':[],'rules':[rule],'version':'legacy-version','revision':1}
    store.save(original,'order_update_policy','w')
    with store.db(write=True) as c:runtime.bootstrap_common(c,'w')
    assert store.get(original['id'],'order_update_policy','w')==original
    assert store.get(runtime.policy_id(workspace='w'),'order_update_policy','w')['rules']==[]
    assert not orders.extra_fields('w','10') and not orders.extra_fields('w','20')
    candidates=store.list_records('order_policy_candidate','w')
    assert len(candidates)==1 and candidates[0]['status']=='pending' and candidates[0]['origin_shops']==['10']
    with store.db(write=True) as c:runtime.bootstrap_common(c,'w')
    assert len(store.list_records('order_policy_scope_history','w'))==1


def test_common_candidate_requires_explicit_versioned_confirmation_and_acks_for_all_shops():
    rule=field_rules.propose(catalog.ORDER,['paid_time'],{'paid_time':100})
    store.save({'id':runtime.legacy_policy_id('10'),'shop_id':'10','fields':[],'rules':[rule]},'order_update_policy','w')
    with store.db(write=True) as c:runtime.bootstrap_common(c,'w')
    common=store.get(runtime.policy_id(workspace='w'),'order_update_policy','w');candidate=store.list_records('order_policy_candidate','w')[0]
    with pytest.raises(ValueError):runtime.adopt_candidates('other',common['version'],[candidate['id']])
    with pytest.raises(ValueError):runtime.adopt_candidates('w','outdated',[candidate['id']])
    result=runtime.adopt_candidates('w',common['version'],[candidate['id']])
    assert not result['loaded']
    for sid in ('10','20'):store.save({'id':sid,'shop_id':sid,'kind':'orders','enabled':True},'capture_schedule','w')
    runtime.acknowledge('w','10')
    with store.db() as c:assert runtime.rule_status(c,'w','10',result['version'])=='waiting'
    runtime.acknowledge('w','20')
    with store.db() as c:assert runtime.rule_status(c,'w','10',result['version'])=='loaded'
    runtime.disable('w',runtime.policy_id(workspace='w'),result['version'])
    assert not orders.extra_fields('w','10') and not orders.extra_fields('w','20')


def test_registry_api_is_scoped_by_auth_and_has_no_order_values():
    from fastapi.testclient import TestClient
    from app.main import app
    data=TestClient(app).get('/api/database/checklist',headers={'X-Shop-ID':'w'}).json()
    assert data['version']==evidence.VERSION and data['checks']['capability']['business_evidence'] is False
    assert 'PRIVATE-ADDRESS' not in json.dumps(data)


def test_grouped_changes_require_context_for_every_source_not_only_first():
    changes=[{'table':catalog.ITEM,'line_item_id':i,'field':'delivery_option_name','before':'old','after':'new',
        'before_known':True,'after_known':True,'policy':'本次需确认'} for i in ('11','12')]
    grouped=planner.group_changes(changes);assert len(grouped)==1
    first={'before':{'id':'11','sku_id':'101','delivery_option_name':'old'},'after':{'id':'11','sku_id':'101','delivery_option_name':'new'},'complete':True}
    options=planner.rules(grouped,'10','w',contexts={(catalog.ITEM,'11'):first})
    assert not options[0]['selectable'] and options[0]['evidence_check']['status']=='missing_evidence'
    second={'before':{'id':'12','sku_id':'102','delivery_option_name':'old'},'after':{'id':'12','sku_id':'102','delivery_option_name':'new'},'complete':True}
    options=planner.rules(grouped,'10','w',contexts={(catalog.ITEM,'11'):first,(catalog.ITEM,'12'):second})
    assert options[0]['selectable']


@pytest.mark.parametrize('field,value',[('is_buyer_request_cancel',True),('request_cancel_time',100)])
def test_optional_buyer_cancel_omission_does_not_block_or_clear_old_value(field,value):
    old=example();old[field]=value
    new=copy.deepcopy(old);new.pop(field)
    before=[{'table':catalog.ORDER,'line_item_id':None,'value':{k:v for k,v in old.items() if k!='line_items'}},
        {'table':catalog.ITEM,'line_item_id':'11','value':old['line_items'][0]}]
    after,changes,can_apply,_=resolution.build_plan(before,new,'w','10')
    assert can_apply and changes==[]
    assert resolution.effect_rows({'before':before,'after':after})==[]
    with store.db(write=True) as c:
        orders.persist(c,'w','10',old)
        orders.persist(c,'w','10',new)
    with store.db() as c:
        saved=resolution.records(c,'w','10','1')
    assert next(r['value'] for r in saved if r['table']==catalog.ORDER)[field]==value


def test_address_updates_automatically_with_encrypted_history_and_private_display():
    old=example();new=copy.deepcopy(old)
    new['recipient_address']={'full_address':'PRIVATE-NEW-ADDRESS'}
    with store.db(write=True) as c:orders.persist(c,'w','10',old)
    with store.db() as c:before=resolution.records(c,'w','10','1')
    _,changes,can_apply,_=resolution.build_plan(before,new,'w','10')
    assert can_apply and changes[0]['policy']=='已批准自动更新'
    assert 'PRIVATE-NEW-ADDRESS' not in json.dumps(changes)
    with store.db(write=True) as c:orders.persist(c,'w','10',new)
    with store.db() as c:saved=resolution.records(c,'w','10','1')
    assert next(r['value'] for r in saved if r['table']==catalog.ORDER)['recipient_address']==new['recipient_address']
    history=store.list_records('order_field_change','w')
    assert len(history)==1 and 'recipient_address' in history[0]['fields']
    assert 'PRIVATE-NEW-ADDRESS' not in json.dumps(history)
    assert raw.unseal(history[0]['sealed_change'])['after']['recipient_address']==new['recipient_address']
    after,_,_,_=resolution.build_plan(before,new,'w','10')
    latest=copy.deepcopy(new);latest['recipient_address']={'full_address':'PRIVATE-LATEST-ADDRESS'}
    conflicts=resolution.relevant_conflicts({'before':before,'after':after},before,latest)
    assert conflicts and 'PRIVATE-' not in json.dumps(conflicts)


def test_optional_cancel_fields_update_when_present_and_do_not_require_missing_values():
    old=example();old['is_buyer_request_cancel']=True
    new=copy.deepcopy(old);new['is_buyer_request_cancel']=False
    assert orders.evaluate_change(catalog.ORDER,old,new,['is_buyer_request_cancel'])['allowed']
    old['request_cancel_time']=100
    check=orders.evaluate_change(catalog.ORDER,old,new,['request_cancel_time'])
    assert check['allowed'] and check['missing']==[]
    assert orders.evaluate_change(catalog.ORDER,old,{**new,'request_cancel_time':200},['request_cancel_time'])['allowed']
    assert orders.evaluate_change(catalog.ORDER,old,{k:v for k,v in new.items() if k!='cancel_time'},['cancel_time'])['status']=='missing_evidence'
    assert not orders.changes_allowed(catalog.ORDER,old,{**new,'recipient_address':'invalid'},['recipient_address'])


def test_cancel_rule_selectable_with_omitted_request_fields_and_changed_address():
    old=example();old.update(status='AWAITING_COLLECTION',is_buyer_request_cancel=True,request_cancel_time=90)
    old.pop('cancel_time')
    new=copy.deepcopy(old);new.update(status='CANCELLED',cancel_time=200,recipient_address={})
    new.pop('is_buyer_request_cancel');new.pop('request_cancel_time')
    with store.db(write=True) as c:orders.persist(c,'w','10',old)
    with store.db() as c:before=resolution.records(c,'w','10','1')
    after,changes,can_apply,_=resolution.build_plan(before,new,'w','10')
    options=planner.rules(planner.group_changes(changes),'10','w',contexts=evidence.contexts_from_records(before,after))
    assert can_apply
    assert any(r['selectable'] and 'cancel_time' in r['fields'] for r in options)
    assert not any(c['field'] in {'is_buyer_request_cancel','request_cancel_time'} for c in changes)
    effects=resolution.effect_rows({'before':before,'after':after})
    assert effects[0]['after']['recipient_address']=={}


def test_public_rules_reject_conflicting_definitions_without_overwriting():
    a=field_rules.propose(catalog.ORDER,['paid_time'],{'paid_time':100})
    b={**a,'id':'another','mode':'follow_platform'}
    with store.db(write=True) as c:
        runtime.save_policy(c,'w','10',[],'first',rules=[a])
    previous=store.get(runtime.policy_id(workspace='w'),'order_update_policy','w')
    with pytest.raises(ValueError),store.db(write=True) as c:
        runtime.save_policy(c,'w','20',[],'conflict',rules=[a,b])
    assert store.get(runtime.policy_id(workspace='w'),'order_update_policy','w')==previous


@pytest.mark.parametrize('field,before,after',[('update_time',100,'not-a-timestamp'),('status','IN_TRANSIT',{}),('rts_time',100,False)])
def test_common_baseline_does_not_accept_wrong_api_value_types(field,before,after):
    assert not orders.changes_allowed(catalog.ORDER,{field:before},{field:after},[field])


def test_simultaneous_workspaces_keep_independent_common_policies_and_receipts():
    rule=save_rule()
    other=field_rules.propose(catalog.ORDER,['paid_time'],{'paid_time':123})
    with store.db(write=True) as c:runtime.save_policy(c,'other','10',[],'other-explicit',rules=[other])
    a=store.get(runtime.policy_id(workspace='w'),'order_update_policy','w')
    b=store.get(runtime.policy_id(workspace='other'),'order_update_policy','other')
    assert a['id']!=b['id'] and a['version']!=b['version']
    assert a['rules']==[rule] and b['rules']==[other]
    runtime.acknowledge('w','10');runtime.acknowledge('other','10')
    assert runtime.runtime_id('10',workspace='w')!=runtime.runtime_id('10',workspace='other')
    assert store.get(runtime.runtime_id('10',workspace='w'),'order_policy_runtime','w')['version']==a['version']
    assert store.get(runtime.runtime_id('10',workspace='other'),'order_policy_runtime','other')['version']==b['version']


def collection_pair():
    before={'id':'1','create_time':100,'update_time':101,'status':'AWAITING_COLLECTION',
            'cancellation_initiator':'BUYER','cancel_reason':'payment',
            'line_items':[{'id':'11','sku_id':'101','cancel_user':'BUYER','cancel_reason':'payment','display_status':'AWAITING_COLLECTION'}]}
    after={'id':'1','create_time':100,'update_time':104,'collection_time':102,'status':'IN_TRANSIT',
           'line_items':[{'id':'11','sku_id':'101','display_status':'IN_TRANSIT'}]}
    return before,after


def test_confirmed_buyer_clearing_is_atomic_and_keeps_encrypted_history():
    before,after=collection_pair()
    with store.db(write=True) as c:
        orders.persist(c,'w','10',before)
        orders.persist(c,'w','10',after)
    history=store.list_records('order_field_change','w')
    assert len(history)==2 and all(r['policy']==orders.COLLECTION_CLEAR for r in history)
    assert all(raw.unseal(r['sealed_change'])['before']['cancel_reason']=='payment' for r in history)


@pytest.mark.parametrize('case',['cancel_time','wrong_sku','line_reason','missing_stamp','other_change','stale','seller'])
def test_collection_does_not_allow_unrelated_changes(case):
    before,after=collection_pair()
    if case=='cancel_time':before['cancel_time']=101
    if case=='wrong_sku':after['line_items'][0]['sku_id']='102'
    if case=='line_reason':after['line_items'][0]['cancel_reason']='payment'
    if case=='missing_stamp':del after['collection_time']
    if case=='other_change':after['price']='22'
    if case=='stale':after['update_time']=101
    if case=='seller':before['cancellation_initiator']='SELLER'
    conflict(before,after)
    assert not store.list_records('order_field_change','w')


def test_collection_deadline_only_fills_a_missing_timestamp():
    rule={**field_rules.legacy_rule(),'id':'collection-deadline-fill-v1','mode':'fill_empty'}
    def accepts(old,new):
        return field_rules.matches(rule,catalog.ORDER,{'collection_due_time':old},{'collection_due_time':new})
    assert accepts(None,123) and accepts('',123)
    assert not any(accepts(a,b) for a,b in [(123,456),(123,None),(None,0),(None,True),(None,1.5)])
