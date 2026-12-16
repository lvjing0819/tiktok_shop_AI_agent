"""Field naming is independent of visibility; generic policies require confirmation."""
import json,re
from pathlib import Path
import pytest
from sqlalchemy import select
from app import field_catalog as catalog,field_rules,store,order_capture as orders,order_policy_runtime as runtime
from app.database_change_plan import rules
from test_database_resolution import setup,send


def test_catalog_covers_all_order_and_item_paths_with_chinese():
    entries=catalog.seed()
    assert len(entries)>400
    for key,item in entries.items():
        assert re.search('[\u4e00-\u9fff]',item['name']),key
        assert item['name'] not in ('其他字段','未知字段')
    for f in ('cancel_reason','cancel_time','cancellation_initiator','paid_time','payment_method_code'):
        assert catalog.label(catalog.ORDER,f)!=f
    assert catalog.label(catalog.ORDER,'payment.total_amount')=='总金额'


def test_cancel_bundle_proposed_then_confirmed_and_consumed(setup):
    fresh=setup[2]
    fresh.update(status='CANCELLED',cancel_reason='Cliente atrasado con el pago',cancel_time=200,cancellation_initiator='SYSTEM')
    plan=send(setup,'recheck').json()
    options=[r for r in plan['rule_options'] if r['selectable']]
    cancel=next(r for r in options if set(r['fields'])=={'cancel_reason','cancel_time','cancellation_initiator'})
    assert cancel['workspace']=='default' and cancel['shop_id']=='ALL'
    assert cancel['definition']['guards']=={'status':'CANCELLED','cancellation_initiator':'SYSTEM'}
    assert {r['field'] for r in cancel['field_names']}==set(cancel['fields'])
    assert not orders.extra_fields('default','1')
    result=send(setup,'apply',plan['plan_id'],adopt_rule_ids=[cancel['id']]).json()
    assert result['checks']['data_verified'] and result['checks']['rule_saved']
    assert not result['checks']['rule_loaded']
    runtime.acknowledge('default','1')
    assert send(setup,'verify').json()['verified']
    with store.db() as conn:
        before={'status':'UNPAID'}
        assert orders.changes_allowed(catalog.ORDER,before,fresh,cancel['fields'],'default','1',conn=conn)
        assert not orders.changes_allowed(catalog.ORDER,before,{**fresh,'cancellation_initiator':'SELLER'},cancel['fields'],'default','1',conn=conn)
        assert not orders.changes_allowed(catalog.ORDER,before,{**fresh,'cancel_reason':''},cancel['fields'],'default','1',conn=conn)
        assert not orders.changes_allowed(catalog.ORDER,{'status':'CANCELLED'},{'status':'UNPAID'},['status'],'default','1',conn=conn)
        assert orders.changes_allowed(catalog.ORDER,{},fresh,cancel['fields'],'default','2',conn=conn)
        assert not orders.changes_allowed(catalog.ORDER,{},fresh,cancel['fields'],'other','2',conn=conn)


@pytest.mark.parametrize('field,value',[('paid_time',200),('payment_method_code','COD'),('delivery_option_name','Standard')])
def test_generic_mutable_fields_follow_same_proposal_shape(field,value):
    change={'field':field,'table':catalog.ORDER,'before':None,'after':value,'before_known':True,'after_known':True,'policy':'本次需确认'}
    context={(catalog.ORDER,None):{'before':{'id':'1','create_time':100},'after':{'id':'1','create_time':100,field:value},'complete':True}}
    option=rules([change],'1','default',contexts=context)[0]
    assert option['selectable'] and option['field_names'][0]['field']==field
    assert all(option.get(k) for k in ('summary','condition','action','exceptions','tables','fields','workspace','shop_id'))
    definition=option['definition']
    assert field_rules.matches(definition,catalog.ORDER,{}, {field:value})
    if field in ('paid_time','payment_method_code'):
        assert not field_rules.matches(definition,catalog.ORDER,{field:value},{field:value})


def test_protected_and_structured_fields_keep_names_and_explain_limits():
    for field,value in [('sku_id','9'),('buyer_email','private@example.com'),('tracking_number','B'),('payment',{'total_amount':'20'})]:
        row={'field':field,'table':catalog.ORDER,'before':None,'after':value,'before_known':True,'after_known':True,'policy':'本次需确认'}
        option=rules([row],'1','default')[0]
        assert not option['selectable'] and option['condition'] and option['action'] and option['exceptions']
        assert option['field_names'][0]['name']!='其他字段'
    assert catalog.visible(catalog.ORDER,'buyer_email','private@example.com')=='已脱敏'
    children=catalog.diff_tree(catalog.ORDER,'payment',{'total_amount':'10'},{'total_amount':'20'})
    assert children==[{'field':'payment.total_amount','label':'总金额','before':'10','after':'20','is_time':False}]
    with pytest.raises(ValueError):field_rules.propose(catalog.ORDER,['tracking_number'],{'tracking_number':'B'})


def test_field_metadata_and_agent_maintenance_never_store_business_values(setup):
    with store.db(write=True) as conn:
        catalog.register(conn,'default',catalog.ORDER,{'buyer_email':'private@example.com','payment':{'total_amount':'91234'}})
    listing=catalog.listing('default',catalog.ORDER)
    assert 'private@example.com' not in json.dumps(listing) and '91234' not in json.dumps(listing)
    field=next(r for r in listing['items'] if r['field']=='cancel_reason')
    catalog.maintain_name('default',catalog.ORDER,'cancel_reason','订单取消原因',field['version'])
    with catalog.names_scope('default'):assert catalog.label(catalog.ORDER,'cancel_reason')=='订单取消原因'
    with catalog.names_scope('other'):assert catalog.label(catalog.ORDER,'cancel_reason')=='取消原因'
    with pytest.raises(ValueError):catalog.maintain_name('default',catalog.ORDER,'cancel_reason','另一名称',field['version'])
    assert not orders.extra_fields('default','1')


def test_rule_listing_uses_same_names_and_scope_in_current_and_history_without_rewriting(setup):
    definition=field_rules.propose(catalog.ORDER,['collection_due_time'],{'collection_due_time':200})
    with store.db(write=True) as conn:
        runtime.save_policy(conn,'default','1',[],'display-only',rules=[definition])
    originals=store.list_records('order_policy_version','default')
    row=runtime.listing('default')['items'][0]
    current=row['rules_display'][0];previous=row['history'][0]['rules_display'][0]
    assert current==previous
    assert current['workspace']=='default' and current['shop_id']=='ALL'
    assert current['field_names'][0]['name']=='揽收截止时间'
    assert current['field_names'][0]['field']=='collection_due_time'
    assert store.list_records('order_policy_version','default')==originals
