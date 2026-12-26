import copy,time
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select,func,update
from app import store,finance_capture as finance,order_ledger as raw,audit_ledger
from app import sku_statement_reconciliation as rule


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'relink.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())


def example():
    now=time.time()
    sku={'sku_id':'101','statement_id':'31','quantity':'1','sku_name':'red','product_name':'watch',
        'revenue_amount':'20','fee_tax_amount':'-2','shipping_cost_amount':'-1','settlement_amount':'17',
        'fee_tax_breakdown':{'fee':{'platform_commission_amount':'-2'},'tax':{}},
        'shipping_cost_breakdown':{'actual_shipping_fee_amount':'-1'},'revenue_breakdown':{'subtotal_before_discount_amount':'20'}}
    before={'order_id':'1','order_create_time':100,'currency':'MYR','total_count':1,
        'revenue_amount':'20','fee_and_tax_amount':'-2','shipping_cost_amount':'-1','settlement_amount':'17','sku_transactions':[sku]}
    after=copy.deepcopy(before);after['sku_transactions'][0]['statement_id']='41'
    header={'id':'31','currency':'MYR','statement_time':200,'payment_id':'90','payment_time':210,
        'fee_amount':'-2','shipping_cost_amount':'-1','settlement_amount':'17','payment_status':'PAID'}
    new_header={**header,'id':'41'}
    def page(sid,rows):return {'fetched_at':now,'response':{'code':0,'request_id':'test-'+sid,'data':{
        'id':sid,'currency':'MYR','total_count':len(rows),'transactions':rows}}}
    flow={k:sku[k] for k in ('revenue_amount','fee_tax_amount','shipping_cost_amount','settlement_amount')}
    flow.update(id='50',type='ORDER',order_id='1')
    row={**finance.summarize_group([sku],'MYR',100),'workspace':'w','shop_id':'10','order_id':'1','sku_id':'101','source_hash':'historical','calculated_at':1.0}
    evidence={'before_order':before,'after_order':after,'old_statements':{'31':header},'new_statements':{'41':new_header},
        'flow_pages':{'31':[page('31',[])],'41':[page('41',[flow])]},'fetched_at':now,'header_fetched_at':now}
    return row,evidence


def proposal(row,evidence):
    return rule.plan(row,evidence['before_order'],evidence['after_order'],evidence['old_statements'],evidence['new_statements'],
        evidence['flow_pages'],fetched_at=evidence['fetched_at'],header_fetched_at=evidence['header_fetched_at'])


def seed():
    row,evidence=example()
    with store.db(write=True) as c:
        c.execute(finance.summaries.insert().values(**row));rule.authorize_policy(c,'w')
    with store.db() as c:
        row=dict(c.execute(select(finance.summaries)).mappings().one())
    return row,evidence


def test_id_only_update_is_read_back_and_preserves_amounts_raw_table_and_history():
    row,evidence=seed();p=proposal(row,evidence)
    with store.db(write=True) as c:identity=rule.apply(c,p,evidence)
    with store.db() as c:
        saved=dict(c.execute(select(finance.summaries)).mappings().one())
        event=store.get(identity,rule.HISTORY_KIND,'w',c)
        assert c.execute(select(func.count()).select_from(finance.records)).scalar_one()==0
    assert saved['base_statement_id']=='41'
    for field in row:
        if field not in ('base_statement_id','source_hash','calculated_at'):assert saved[field]==row[field]
    history=raw.unseal(event['sealed']);assert history['before']==row and history['after']==saved
    assert raw.digest(saved)==event['after_hash'] and history['evidence']==evidence
    assert len(store.list_records('order_summary_dirty','w'))==1
    assert rule.reference_mapping(evidence['after_order'],evidence['after_order'],'1')=={'41':'41'}


@pytest.mark.parametrize('field,value',[('payment_time',207),('payment_status','PROCESSING'),('payment_id','91'),
    ('fee_amount','-1'),('shipping_cost_amount','-2'),('settlement_amount','18'),('currency','THB'),('statement_time',201)])
def test_any_other_statement_field_change_requires_confirmation(field,value):
    row,evidence=example();evidence['new_statements']['41'][field]=value
    with pytest.raises(rule.RecheckRequired,match='STATEMENT_FIELDS_CHANGED'):proposal(row,evidence)


@pytest.mark.parametrize('field,value',[('quantity','2'),('revenue_amount','21'),('fee_tax_amount','-3'),
    ('shipping_cost_amount','-2'),('settlement_amount','16'),('sku_name','blue')])
def test_sku_changes_cannot_hide_behind_equal_order_net(field,value):
    row,evidence=example();evidence['after_order']['sku_transactions'][0][field]=value
    with pytest.raises(rule.RecheckRequired,match='SKU_FINANCIAL_FIELDS_CHANGED'):proposal(row,evidence)


def test_equal_fee_total_does_not_hide_changed_fee_breakdown():
    row,evidence=example();evidence['after_order']['sku_transactions'][0]['fee_tax_breakdown']['fee']={
        'platform_commission_amount':'-1','transaction_fee_amount':'-1'}
    with pytest.raises(rule.RecheckRequired,match='SKU_FINANCIAL_FIELDS_CHANGED'):proposal(row,evidence)


def test_missing_and_new_zero_fee_field_are_not_treated_as_identical():
    row,evidence=example();evidence['after_order']['sku_transactions'][0]['fee_tax_breakdown']['fee']['new_fee_amount']='0'
    with pytest.raises(rule.RecheckRequired,match='SKU_FINANCIAL_FIELDS_CHANGED'):proposal(row,evidence)


@pytest.mark.parametrize('change',['missing_count','wrong_count','next_page','missing_sku'])
def test_incomplete_order_response_cannot_authorize_update(change):
    row,evidence=example();after=evidence['after_order']
    if change=='missing_count':after.pop('total_count')
    if change=='wrong_count':after['total_count']=2
    if change=='next_page':after['next_page_token']='more'
    if change=='missing_sku':after['sku_transactions'][0].pop('sku_id')
    with pytest.raises(raw.LedgerError):proposal(row,evidence)


def test_old_statement_still_returning_order_is_not_replaced():
    row,evidence=example();old=evidence['flow_pages']['31'][0]['response']['data']
    old.update(total_count=1,transactions=[{'id':'51','order_id':'1','type':'ORDER'}])
    with pytest.raises(rule.RecheckRequired,match='OLD_STATEMENT_STILL_HAS_ORDER'):proposal(row,evidence)


@pytest.mark.parametrize('field,value',[('total_count',2),('next_page_token','missing-page')])
def test_incomplete_statement_pages_cannot_prove_old_order_absent(field,value):
    row,evidence=example();evidence['flow_pages']['31'][0]['response']['data'][field]=value
    with pytest.raises(rule.RecheckRequired,match='INCOMPLETE_STATEMENT_API'):proposal(row,evidence)


def test_adjustment_order_link_also_prevents_false_absence():
    row,evidence=example();data=evidence['flow_pages']['31'][0]['response']['data']
    data.update(total_count=1,transactions=[{'id':'51','type':'LOGISTICS_REIMBURSEMENT','adjustment_order_id':'1'}])
    with pytest.raises(rule.RecheckRequired,match='OLD_STATEMENT_STILL_HAS_ORDER'):proposal(row,evidence)


def test_current_statement_must_reconcile_order_amounts():
    row,evidence=example();evidence['flow_pages']['41'][0]['response']['data']['transactions'][0]['settlement_amount']='18'
    with pytest.raises(rule.RecheckRequired,match='NEW_STATEMENT_AMOUNT_MISMATCH'):proposal(row,evidence)


def test_duplicate_financial_signatures_are_ambiguous_even_with_same_amounts():
    row,evidence=example()
    for name in ('before_order','after_order'):
        doc=evidence[name];doc['sku_transactions']*=2;doc['total_count']=2
    with pytest.raises(rule.RecheckRequired,match='AMBIGUOUS_FINANCIAL_MATCH'):proposal(row,evidence)


@pytest.mark.parametrize('change',['order','header','flows'])
def test_stale_evidence_never_writes(change):
    row,evidence=example();old=time.time()-rule.MAX_AGE-1
    if change=='order':evidence['fetched_at']=old
    if change=='header':evidence['header_fetched_at']=old
    if change=='flows':evidence['flow_pages']['31'][0]['fetched_at']=old
    with pytest.raises(rule.RecheckRequired,match='STALE_API_EVIDENCE'):proposal(row,evidence)


def test_concurrent_summary_change_is_not_overwritten():
    row,evidence=seed();p=proposal(row,evidence)
    with store.db(write=True) as c:c.execute(update(finance.summaries).values(calculated_at=2.0))
    with pytest.raises(rule.RecheckRequired,match='SUMMARY_CHANGED_DURING_RECHECK'):
        with store.db(write=True) as c:rule.apply(c,p,evidence)
    assert not store.list_records(rule.HISTORY_KIND,'w')


def test_tampering_plan_cannot_modify_adjustment_money():
    row,evidence=seed();p=proposal(row,evidence)
    p['references']['adjustment_details']=[{'type':'REFUND_ADJUSTMENT','amount':'100','statement_id':'41'}]
    with pytest.raises(rule.RecheckRequired,match='PLAN_OR_EVIDENCE_CHANGED'):
        with store.db(write=True) as c:rule.apply(c,p,evidence)
    assert not store.list_records(rule.HISTORY_KIND,'w')


def test_audit_failure_rolls_back_id_history_and_dirty_queue(monkeypatch):
    row,evidence=seed();p=proposal(row,evidence)
    monkeypatch.setattr(audit_ledger,'append',lambda *a,**kw:(_ for _ in ()).throw(RuntimeError('audit unavailable')))
    with pytest.raises(RuntimeError,match='audit unavailable'):
        with store.db(write=True) as c:rule.apply(c,p,evidence)
    with store.db() as c:assert c.execute(select(finance.summaries.c.base_statement_id)).scalar_one()=='31'
    assert not store.list_records(rule.HISTORY_KIND,'w') and not store.list_records('order_summary_dirty','w')


def test_policy_scope_and_definition_cannot_be_silently_changed():
    with store.db(write=True) as c:rule.authorize_policy(c,'w')
    assert not store.list_records(rule.POLICY_KIND,'other')
    with store.db(write=True) as c:store.put(c,rule.POLICY_KIND,{'id':rule.POLICY,'enabled':False},'w')
    with pytest.raises(rule.RecheckRequired,match='POLICY_DEFINITION_CHANGED'):
        with store.db(write=True) as c:rule.authorize_policy(c,'w')


@pytest.mark.parametrize('header_changed',[False,True])
def test_cli_committed_result_and_pending_evidence_use_real_storage(tmp_path,monkeypatch,header_changed):
    import asyncio,csv,importlib.util,json,sqlite3
    from pathlib import Path
    from types import SimpleNamespace
    row,evidence=seed()
    script=Path(__file__).resolve().parents[1]/'scripts/reconcile_sku_statements.py'
    spec=importlib.util.spec_from_file_location('reconcile_cli_test',script)
    cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
    history=tmp_path/'history.sqlite'
    c=sqlite3.connect(history)
    c.execute('create table platform_financial_records_v1 (workspace text, shop_id text, source text, source_id text, sealed text)')
    for source,identity,record in [('statement','31',evidence['old_statements']['31']),('order_financial','1',evidence['before_order'])]:
        c.execute('insert into platform_financial_records_v1 values (?,?,?,?,?)',('w','10',source,identity,raw.seal({'record':record})))
    c.commit();c.close()
    candidates=tmp_path/'candidates.csv'
    with candidates.open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=['workspace','shop_id','order_id','sku_id','field','stored','live'])
        writer.writeheader();writer.writerow({'workspace':'w','shop_id':'10','order_id':'1','sku_id':'101',
            'field':'base_statement_id','stored':'31','live':'41'})
    calls=[]
    class FakeClient:
        def __init__(self,auth):self.evidence=[]
        async def statements(self,shop,lo,hi):
            header=copy.deepcopy(evidence['new_statements']['41'])
            if header_changed:header['payment_time']=211
            return {'41':header},time.time()
        async def get(self,shop,path,query):
            calls.append(path)
            return {'fetched_at':time.time(),'response':{'code':0,'request_id':'test-order','data':evidence['after_order']}}
        async def flows(self,shop,sid):return evidence['flow_pages'][sid]
    monkeypatch.setattr(cli,'Client',FakeClient)
    monkeypatch.setattr(cli,'credentials',lambda *args:{})
    output=tmp_path/'output'
    asyncio.run(cli.run(SimpleNamespace(workspace='w',history_db=history,candidate_csv=candidates,output=output,apply=True)))
    receipt=json.loads((output/'receipt.json').read_text())
    assert receipt['updated']==(0 if header_changed else 1)
    assert receipt['pending']==(1 if header_changed else 0)
    assert receipt['raw_financial_table_unchanged'] is True
    with store.db() as c:saved=c.execute(select(finance.summaries)).mappings().one()
    assert saved['base_statement_id']==('31' if header_changed else '41')
    runs=store.list_records('sku_statement_run','w');assert len(runs)==1 and runs[0]['status']=='completed'
    notices=store.list_records('financial_decision','w')
    if header_changed:
        assert not calls and len(notices)==1
        assert notices[0]['reason_counts']=={'STATEMENT_FIELDS_CHANGED':1}
        proof=raw.unseal(notices[0]['sealed_evidence'])
        assert proof['before']['record']['payment_time']==210 and proof['after']['record']['payment_time']==211
    else:
        assert len(calls)==1 and not notices
        event=store.list_records(rule.HISTORY_KIND,'w')[0]
        assert event['after_hash']==raw.digest(dict(saved))


def flow_case():
    row,e=example()
    e['historical_flows']={'31':[dict(e['flow_pages']['41'][0]['response']['data']['transactions'][0],id='99')]}
    e['new_statements']['41'].update(payment_time=214,fee_amount='-3',shipping_cost_amount='0')
    for header in (e['old_statements']['31'],e['new_statements']['41']):
        header['adjustment_amount']='0'
    return row,e


def flow_plan(row,e):
    return rule.plan(row,e['before_order'],e['after_order'],e['old_statements'],e['new_statements'],
        e['flow_pages'],fetched_at=e['fetched_at'],header_fetched_at=e['header_fetched_at'],
        historical_flows=e['historical_flows'])


def test_v2_flow_rule_accepts_balanced_classification_and_keeps_original_evidence():
    row,_=seed()
    _,e=flow_case()
    p=flow_plan(row,e)
    with store.db(write=True) as conn:
        rule.authorize_policy(conn,'w',rule.FLOW_POLICY)
        ident=rule.apply(conn,p,e)
    with store.db() as conn:
        event=store.get(ident,rule.HISTORY_KIND,'w',conn)
        assert event['policy']==rule.RELINK
        assert raw.unseal(event['sealed'])['evidence']==e
        assert conn.execute(select(finance.summaries.c.base_statement_id)).scalar_one()=='41'


@pytest.mark.parametrize('key,value',[('payment_status','PENDING'),('payment_id','31'),
    ('settlement_amount','18'),('fee_amount','-2'),('currency','THB'),('adjustment_amount','5')])
def test_v2_rejects_unverified_header_changes(key,value):
    row,e=flow_case()
    e['new_statements']['41'][key]=value
    with pytest.raises(rule.RecheckRequired):flow_plan(row,e)


def test_v2_checks_adjustments_and_order_details_even_if_net_matches():
    row,e=flow_case()
    data=e['flow_pages']['41'][0]['response']['data']
    adj=dict(id='101',type='LOGISTICS_REIMBURSEMENT',adjustment_id='200',adjustment_order_id='1',adjustment_amount='12')
    data['transactions'].append(adj);data['total_count']=2
    e['historical_flows']['31'].append(dict(adj,id='98'))
    e['new_statements']['41']['adjustment_amount']='12'
    assert flow_plan(row,e)['policy']==rule.RELINK
    for field,value in [('type','SATISFACTION_SUBSIDY'),('adjustment_order_id','3'),('adjustment_amount','13'),('adjustment_id','201')]:
        old=adj[field];adj[field]=value
        with pytest.raises(rule.RecheckRequired):flow_plan(row,e)
        adj[field]=old
    data['transactions'][0]['fee_tax_breakdown']={'fee':{'platform_commission_amount':'-1'}}
    with pytest.raises(rule.RecheckRequired):flow_plan(row,e)


@pytest.mark.parametrize('path',rule.ZERO_PATHS)
def test_approved_added_zero_only_one_way(path):
    row,e=flow_case()
    a=e['before_order']['sku_transactions'][0]
    b=e['after_order']['sku_transactions'][0]
    parent=b
    *prefix,k=path.split('.')
    for part in prefix:parent=parent[part]
    parent[k]='0'
    with pytest.raises(rule.RecheckRequired):flow_plan(row,e)
    assert rule.reference_mapping(e['before_order'],e['after_order'],'1',allow_zero=True)=={'31':'41'}
    for bad in ['0.01','-1',None,False]:
        parent[k]=bad
        with pytest.raises(rule.RecheckRequired):rule.reference_mapping(e['before_order'],e['after_order'],'1',allow_zero=True)
    del parent[k]
    for part in prefix:a=a[part]
    a[k]='0'
    with pytest.raises(rule.RecheckRequired):rule.reference_mapping(e['before_order'],e['after_order'],'1',allow_zero=True)


def test_v3_rechecks_native_fees_and_archives_unmodified_response():
    import base64,zlib,json
    row,_=seed()
    _,e=flow_case()
    old=e['historical_flows']['31'][0]
    new=e['flow_pages']['41'][0]['response']['data']['transactions'][0]
    old['shipping_cost_breakdown']={}
    new['shipping_cost_breakdown']={'address_correction_fee':'0'}
    e['after_order']['sku_transactions'][0]['shipping_cost_breakdown']['address_correction_fee']='0'
    def make():
        return rule.plan(row,e['before_order'],e['after_order'],e['old_statements'],e['new_statements'],
            e['flow_pages'],fetched_at=e['fetched_at'],header_fetched_at=e['header_fetched_at'],
            historical_flows=e['historical_flows'],allow_zero=True)
    new['shipping_cost_breakdown']['other']='0'
    with pytest.raises(rule.RecheckRequired):make()
    del new['shipping_cost_breakdown']['other']
    with store.db(write=True) as conn:
        rule.authorize_policy(conn,'w',rule.ZERO_POLICY)
        ident=rule.apply(conn,make(),e)
    with store.db() as conn:
        entry=store.get(ident,rule.HISTORY_KIND,'w',conn)
        val=raw.unseal(entry['sealed'])['evidence']['zlib_base64']
        assert json.loads(zlib.decompress(base64.b64decode(val)))==e


@pytest.mark.parametrize('link',['adjustment_order_id','associated_order_id','order_id'])
def test_other_order_reclassified_does_not_block_but_reassignment_does(link):
    row,e=flow_case()
    old={'id':'100','adjustment_id':'200',link:'2','type':'PLATFORM_REIMBURSEMENT','adjustment_amount':'28.84'}
    new=dict(old,id='101',type='SATISFACTION_SUBSIDY')
    data=e['flow_pages']['41'][0]['response']['data']
    e['historical_flows']['31'].append(old)
    data['transactions'].append(new)
    data['total_count']=2
    assert flow_plan(row,e)['references']['base_statement_id']=='41'
    for a,b in [('1','2'),('2','1'),('1','1')]:
        old[link],new[link]=a,b
        with pytest.raises(rule.RecheckRequired):flow_plan(row,e)


def test_supplement_rule_preserves_actual_commission_and_refuses_missing_or_unknown_fields():
    _,e=flow_case()
    old=e['before_order'];new=e['after_order']
    a=old['sku_transactions'][0]['fee_tax_breakdown']['fee']
    b=new['sku_transactions'][0]['fee_tax_breakdown']['fee']
    a.update(affiliate_commission_amount='-0.2',affiliate_commission_amount_before_pit='-0.2')
    b.update(affiliate_commission_amount='-0.2',affiliate_commission_amount_before_pit='0')
    def match():return rule.reference_mapping(old,new,'1',allow_zero=True,allow_supplement=True)
    assert match()=={'31':'41'}
    b['affiliate_commission_amount']='-0.21'
    with pytest.raises(rule.RecheckRequired):match()
    b['affiliate_commission_amount']='-0.2'
    b['unknown_amount']='0'
    with pytest.raises(rule.RecheckRequired):match()
    del b['unknown_amount'],b['affiliate_commission_amount_before_pit']
    with pytest.raises(rule.RecheckRequired):match()


def test_supplement_rule_applies_only_to_order_not_adjustment():
    a=dict(id='100',type='ORDER',order_id='1',supplementary_component={'platform_discount_amount':'3'})
    b=dict(a,id='101',supplementary_component={'platform_discount_amount':'0'})
    rule.verify_native([a],[b],'1',False,True,True)
    adj=dict(a,id='102',type='LOGISTICS_REIMBURSEMENT',adjustment_id='999')
    with pytest.raises(rule.RecheckRequired):
        rule.verify_native([a,adj],[b,dict(adj,supplementary_component=b['supplementary_component'])],'1',False,True,True)


def test_supplement_apply_retains_exact_evidence():
    row,_=seed()
    _,e=flow_case()
    for name,value in [('before_order','0'),('after_order','-0.9')]:
        e[name]['sku_transactions'][0]['shipping_cost_breakdown']['supplementary_component']={'refunded_customer_shipping_fee_amount':value}
    p=rule.plan(row,e['before_order'],e['after_order'],e['old_statements'],e['new_statements'],
        e['flow_pages'],fetched_at=e['fetched_at'],header_fetched_at=e['header_fetched_at'],
        historical_flows=e['historical_flows'],allow_zero=True,allow_supplement=True)
    with store.db(write=True) as conn:
        rule.authorize_policy(conn,'w',rule.SUPPLEMENT_POLICY)
        identity=rule.apply(conn,p,e)
    with store.db() as conn:
        event=store.get(identity,rule.HISTORY_KIND,'w',conn)
        assert event['policy']==rule.SUPPLEMENT_POLICY['id'] and event['evidence_hash']==p['evidence_hash']
        assert raw.unseal(event['sealed'])['after']['net_settlement_amount']==row['net_settlement_amount']


def test_zero_net_payment_exception_never_allows_nonzero_or_missing_net():
    _,e=flow_case()
    a,b=e['old_statements']['31'],e['new_statements']['41']
    a['settlement_amount']=b['settlement_amount']='0'
    b.pop('payment_time');b.pop('payment_id');b['payment_status']='PROCESSING'
    rule.check_header(a,b,'31','41',zero_net=True)
    with pytest.raises(rule.RecheckRequired):rule.check_header(a,b,'31','41')
    for old,new in [('0','0.01'),('-1','0'),('1','1'),('0',None)]:
        a['settlement_amount'],b['settlement_amount']=old,new
        with pytest.raises((rule.RecheckRequired,finance.ReviewRequired)):
            rule.check_header(a,b,'31','41',zero_net=True)


def test_zero_net_still_checks_sku_and_native_and_retains_payment_evidence():
    row,_=seed()
    _,e=flow_case()
    a,b=e['old_statements']['31'],e['new_statements']['41']
    a['settlement_amount']=b['settlement_amount']='0'
    b.pop('payment_id');b.pop('payment_time');b['payment_status']='PROCESSING'
    def make():
        return rule.plan(row,e['before_order'],e['after_order'],e['old_statements'],e['new_statements'],
            e['flow_pages'],fetched_at=e['fetched_at'],header_fetched_at=e['header_fetched_at'],
            historical_flows=e['historical_flows'],allow_zero=True,allow_supplement=True,zero_net=True)
    sku=e['after_order']['sku_transactions'][0]
    sku['settlement_amount']='16.99'
    with pytest.raises(rule.RecheckRequired):make()
    sku['settlement_amount']='17'
    flow=e['flow_pages']['41'][0]['response']['data']['transactions'][0]
    flow['fee_tax_amount']='-3'
    with pytest.raises(rule.RecheckRequired):make()
    flow['fee_tax_amount']='-2'
    with store.db(write=True) as conn:
        rule.authorize_policy(conn,'w',rule.ZERO_NET_POLICY)
        identity=rule.apply(conn,make(),e)
    with store.db() as conn:
        event=store.get(identity,rule.HISTORY_KIND,'w',conn)
        assert event['policy']==rule.ZERO_NET_POLICY['id']
        import json,zlib,base64
        archive=raw.unseal(event['sealed'])['evidence']['zlib_base64']
        assert json.loads(zlib.decompress(base64.b64decode(archive)))==e


def test_current_policy_uses_workspace_approval_and_only_relaxes_zero_bills():
    row,_=seed()
    _,e=flow_case()
    with store.db(write=True) as c:
        with pytest.raises(rule.RecheckRequired, match='POLICY_NOT_LOADED'):
            rule.plan_current(c,row,e)
        rule.authorize_policy(c,'w',rule.SUPPLEMENT_POLICY)
        rule.authorize_policy(c,'w',rule.ZERO_NET_POLICY)
        assert rule.plan_current(c,row,e)['policy']==rule.SUPPLEMENT_POLICY['id']
        e['new_statements']['41'].pop('payment_id')
        with pytest.raises(rule.RecheckRequired, match='INCOMPLETE_STATEMENT_HEADERS'):
            rule.plan_current(c,row,e)
        e['new_statements']['41']['settlement_amount']='0'
        with pytest.raises(rule.RecheckRequired):
            rule.plan_current(c,row,e)
        e['old_statements']['31']['settlement_amount']='0'
        assert rule.plan_current(c,row,e)['policy']==rule.ZERO_NET_POLICY['id']
        with pytest.raises(rule.RecheckRequired, match='POLICY_NOT_LOADED'):
            rule.plan_current(c,dict(row,workspace='unapproved'),e)
        e['after_order']['sku_transactions'][0]['shipping_cost_amount']='0.86'
        with pytest.raises(rule.RecheckRequired, match='SKU_FINANCIAL_FIELDS_CHANGED'):
            rule.plan_current(c,row,e)
