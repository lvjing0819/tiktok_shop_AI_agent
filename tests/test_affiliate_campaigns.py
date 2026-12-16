import asyncio
import copy
import csv
import io
import time
from datetime import datetime,timedelta,timezone
import httpx
import pytest
from cryptography.fernet import Fernet
from app import store,harness
from app import affiliate_campaigns as campaigns,affiliate_engine as engine
from app.affiliate_transport import OfficialClient,SEARCH,QUOTA,ELIGIBILITY,COLLABORATIONS,PRODUCTS,allowed
from app.tool_registry import ExecutionError


def run(coro):return asyncio.run(coro)


class Platform:
    def __init__(self):
        self.calls=[];self.groups={};self.multi=False;self.search_rows=[];self.timeout=False
        self.connection_id='test-grant';self.shop={'id':'11','region':'MX','name':'Test shop'}
    async def __aenter__(self):return self
    async def __aexit__(self,*_):pass
    def detail(self,key,payload):
        product=payload['products'][0]
        return {'id':key,'name':payload['name'],'end_time':int(payload['end_time']),'free_sample_rule':copy.deepcopy(payload['free_sample_rule']),'products':[{'id':product['id'],'status':'LIVE','collaboration_status':'NORMAL','commission_effective_status':'EFFECTIVE_ALL','commission':{'rate':product.get('target_commission_rate',product.get('commission_rate')),'shop_ads_commission_rate':product.get('shop_ads_commission_rate',product.get('target_ad_commission_rate'))}}],'creator_invited_count':len(payload['creator_user_open_ids']),'creators':[{'creator_open_id':oid,'selection_region':'MX','collaboration_status':'NORMAL','product_effective_status':'EFFECTIVE_ALL'} for oid in payload['creator_user_open_ids']],'seller_contact_info':{'email':'contact@example.invalid'}}
    async def call(self,path,method='GET',query=None,body=None,write=False,**kwargs):
        self.calls.append({'path':path,'method':method,'query':copy.deepcopy(query),'body':copy.deepcopy(body),'write':write})
        if path=='/authorization/202309/shops':data={'shops':[self.shop]}
        elif path==PRODUCTS+'/search':
            rows=[{'id':'111','title':'Runtime product'}]
            if self.multi:rows.append({'id':'222','title':'Second match'})
            data={'products':rows,'total_count':len(rows)}
        elif path==PRODUCTS+'/111':data={'status':'ACTIVATE','title':'Runtime product'}
        elif path=='/product/202309/categories':data={'categories':[{'id':'901','parent_id':'0','local_name':'女装和内衣'},{'id':'902','parent_id':'901','local_name':'Child A'},{'id':'903','parent_id':'901','local_name':'Child B'}]}
        elif path==QUOTA:data={'data':{'shop_id':'11','unlimited':True}}
        elif path==SEARCH:data={'creators':self.search_rows,'next_page_token':'cursor-2','search_key':'session-1'}
        elif path==ELIGIBILITY:data={'is_batch_quota_consumable':True,'creator_eligibility_results':[{'creator_open_id':r['creator_open_id'],'is_creator_follower_count_threshold_met':True,'is_creator_level_quota_available':True} for r in body['creator_infos']]}
        elif path==COLLABORATIONS+'/search':data={'target_collaborations':[{'id':key,'name':v['name'],'update_time':1} for key,v in self.groups.items()],'total_count':len(self.groups)}
        elif write:
            if self.timeout:return {'kind':'network_error','timeout':True,'write_outcome_unknown':True}
            key=path.rsplit('/',1)[-1] if method=='PUT' else str(1000+len(self.groups))
            self.groups[key]=self.detail(key,body)
            data={'target_collaboration':{'id':key}} if method=='POST' else {'update_failed':{}}
        elif path.startswith(COLLABORATIONS+'/'):data={'target_collaboration':copy.deepcopy(self.groups[path.rsplit('/',1)[-1]])}
        else:raise AssertionError('Unexpected mocked endpoint '+path)
        return {'kind':'success','http_status':200,'code':0,'data':data,'request_id':'proof-'+str(len(self.calls))}


@pytest.fixture
def setup(tmp_path,monkeypatch):
    monkeypatch.setenv('DATABASE_URL','sqlite:///'+str(tmp_path/'test.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    platform=Platform();monkeypatch.setattr(campaigns,'OfficialClient',lambda *args,**kwargs:platform)
    run_record={'id':'run-test','status':'completed','revision':1,'plan_hash':'plan-test','approval':{'approved':True,'revision':1,'plan_hash':'plan-test','resolved_writes':{}}}
    store.save(run_record,'operation_run','default')
    ctx={'workspace':'default','run_id':'run-test','operation_id':'prepare-step','step_id':'prepare','assert_current':lambda conn:store.get('run-test','operation_run','default',conn)}
    args={'shop_id':'11','seller_sku':'NEW-PRODUCT','market':'MX','target_count':100,'contact_email':'contact@example.invalid'}
    return platform,ctx,args


def create_job(setup,monkeypatch,target=100):
    platform,ctx,args=setup;args={**args,'target_count':target}
    if target is None:args['stop_at']=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
    prepared=run(campaigns.prepare(ctx,args))['data']
    start_args={k:prepared[k] for k in ('draft_id','revision','draft_hash')}
    send_ctx={**ctx,'operation_id':'send-step','step_id':'send'}
    record=store.get('run-test','operation_run','default')
    record['approval']['resolved_writes']['send']=harness.digest([record['plan_hash'],'send','affiliate.invite',campaigns.VERSION,start_args])
    store.save(record,'operation_run','default')
    started=run(campaigns.start(send_ctx,start_args))
    key=started['data']['campaign_id'];job=campaigns.load(campaigns.JOB,'default',key)
    return platform,job,send_ctx,start_args


def profile(i,followers=20000):
    return {'creator_open_id':'creator-'+str(i),'username':'creator'+str(i),'nickname':'Creator','follower_count':followers,'selection_region':'MX','category_ids':['901'],'checked_at':time.time()}


def test_product_role_only_and_external_write_approval():
    registry=harness.registry()
    assert registry.get('affiliate.invite','product').effect=='external_write'
    assert registry.get('affiliate.prepare','product').effect=='draft'
    for role in ('content','ads','research'):
        with pytest.raises(ExecutionError):registry.get('affiliate.invite',role)


def test_prepare_resolves_runtime_product_and_real_category_without_sending(setup):
    platform,ctx,args=setup
    output=run(campaigns.prepare(ctx,args))
    assert output['status']=='completed' and output['data']['invitations_sent']==0
    terms=output['data']['terms']
    assert terms['product_id']=='111' and terms['category_id']=='901'
    assert terms['minimum_followers']==10001
    assert terms['standard_commission_rate']==1500 and terms['ads_commission_rate']==500
    assert terms['free_sample_rule']['is_sample_approval_exempt'] is False
    assert not any(c['write'] for c in platform.calls)


def test_multiple_matching_products_require_selection(setup):
    platform,ctx,args=setup;platform.multi=True
    output=run(campaigns.prepare(ctx,args))
    assert output['status']=='waiting_input' and len(output['data']['product_choices'])==2
    assert not store.list_records(campaigns.JOB,'default')


def test_business_email_reused_only_from_same_shop_and_product(setup):
    platform,ctx,args=setup
    payload={'name':'existing-contact','end_time':'1891576799','products':[{'id':'111','target_commission_rate':1500,'shop_ads_commission_rate':500}],'free_sample_rule':campaigns.SAMPLE,'creator_user_open_ids':['old-creator']}
    platform.groups['8888']=platform.detail('8888',payload)
    args={k:v for k,v in args.items() if k!='contact_email'}
    response=run(campaigns.prepare(ctx,args))
    assert response['data']['terms']['contact_email']=='contact@example.invalid'
    assert not any(c.get('write') for c in platform.calls)


def test_missing_bound_or_unrepresentable_batch_total_rejected(setup):
    _,ctx,args=setup
    with pytest.raises(ExecutionError):run(campaigns.prepare(ctx,{**args,'target_count':None}))
    with pytest.raises(ExecutionError):run(campaigns.prepare(ctx,{**args,'target_count':95}))
    assert campaigns.batch_sizes(99)==[50,49]


def test_start_is_idempotent_and_bound_to_approved_draft(setup,monkeypatch):
    platform,job,ctx,args=create_job(setup,monkeypatch)
    repeated=run(campaigns.start(ctx,args))
    assert repeated['data']['campaign_id']==job['id']
    assert len(store.list_records(campaigns.JOB,'default'))==1
    assert not any(c['write'] for c in platform.calls)
    assert repeated['data']['confirmed_unique_invites']==0
    with pytest.raises(ExecutionError):campaigns.status_data('other-workspace',job['id'])


def test_unapproved_or_changed_frozen_parameters_cannot_start(setup):
    _,ctx,args=setup
    prepared=run(campaigns.prepare(ctx,args))['data'];values={k:prepared[k] for k in ('draft_id','revision','draft_hash')}
    with pytest.raises(ExecutionError):run(campaigns.start({**ctx,'step_id':'send'},values))
    with pytest.raises(ExecutionError):run(campaigns.start(ctx,{**values,'draft_hash':'0'*64}))


def test_search_exact_followers_category_market_and_cursor(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    platform.search_rows=[profile(1,10000),profile(2,10001),{**profile(3),'selection_region':'TH'}]
    worker=engine.Engine('default',job,platform)
    run(worker.search())
    assert set(job['creators'])=={'creator-2'}
    request=next(c for c in platform.calls if c['path']==SEARCH)
    assert request['body']=={'follower_demographics':{'count_range':{'count_ge':10001,'count_le':-1}},'category':[{'parent_category_id':'901','child_category_id_list':['902','903']}]}
    job['search']['next_at']=0;platform.search_rows=[]
    # Change the returned cursor so this is a real progression rather than a loop.
    original=platform.call
    async def page2(path,**kwargs):
        value=await original(path,**kwargs)
        if path==SEARCH:value['data']['next_page_token']='cursor-3'
        return value
    platform.call=page2
    run(worker.search())
    request=[c for c in platform.calls if c['path']==SEARCH][-1]
    assert request['query']['page_token']=='cursor-2' and request['body']['search_key']=='session-1'


def test_100_means_two_verified_50_person_batches_not_searches_or_submissions(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    job['creators']={profile(i)['creator_open_id']:profile(i) for i in range(100)}
    worker=engine.Engine('default',job,platform)
    assert run(worker.dispatch(None,50,50))
    assert job['confirmed_unique_invites']==0 and job['operation']
    assert run(worker.reconcile()) and job['confirmed_unique_invites']==50
    assert run(worker.dispatch(None,50,50))
    assert run(worker.reconcile()) and job['confirmed_unique_invites']==100
    assert len(worker.sent())==100
    writes=[c for c in platform.calls if c['write']]
    assert len(writes)==2 and all(len(c['body']['creator_user_open_ids'])==50 for c in writes)
    assert set(writes[0]['body']['creator_user_open_ids']).isdisjoint(writes[1]['body']['creator_user_open_ids'])
    run(worker.advance());assert job['status']=='completed'
    worker.save()
    rows=list(csv.DictReader(io.StringIO(campaigns.csv_data('default',job['id']).decode('utf-8-sig'))))
    assert len(rows)==100 and len({r['creator_open_id'] for r in rows})==100


def test_partial_16_person_batch_is_filled_without_removing_or_reinviting_existing(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    job['spec']['target_count']=None
    job['creators']={profile(i)['creator_open_id']:profile(i) for i in range(50)}
    payload={'name':'existing-task-batch','end_time':job['spec']['end_time'],'products':[{'id':'111','target_commission_rate':1500,'shop_ads_commission_rate':500}],'free_sample_rule':campaigns.SAMPLE,'creator_user_open_ids':['creator-'+str(i) for i in range(16)]}
    platform.groups['9001']=platform.detail('9001',payload)
    group={'id':'9001','name':payload['name'],'creator_ids':payload['creator_user_open_ids'],'allocated_size':50}
    job['groups']=[group];job['confirmed_unique_invites']=16
    worker=engine.Engine('default',job,platform)
    assert run(worker.dispatch(group,32,34))
    write=[c for c in platform.calls if c['write']][0]
    assert write['method']=='PUT' and len(write['body']['creator_user_open_ids'])==50
    assert set(payload['creator_user_open_ids'])<=set(write['body']['creator_user_open_ids'])
    assert write['body']['products'][0]['target_ad_commission_rate']==500
    assert run(worker.reconcile()) and job['confirmed_unique_invites']==50


def test_timeout_is_reconciled_without_resubmission(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch);platform.timeout=True
    job['creators']={profile(i)['creator_open_id']:profile(i) for i in range(50)}
    worker=engine.Engine('default',job,platform)
    run(worker.dispatch(None,50,50))
    run(worker.reconcile());run(worker.reconcile())
    assert len([c for c in platform.calls if c['write']])==1
    assert job['status']=='reconciling' and job['confirmed_unique_invites']==0


def test_continuous_campaign_passes_100_and_keeps_48_to_50_per_group(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch,target=None)
    job['creators']={profile(i)['creator_open_id']:profile(i) for i in range(150)}
    worker=engine.Engine('default',job,platform)
    for _ in range(3):
        group,minimum,maximum=worker.allocation()
        assert run(worker.dispatch(group,minimum,maximum))
        assert run(worker.reconcile())
    assert job['confirmed_unique_invites']==150 and worker.allocation()==(None,48,50)
    assert all(48<=len(group['creator_ids'])<=50 for group in job['groups'])


def test_stop_time_blocks_new_writes(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    job['spec']['stop_at_epoch']=time.time()-1
    worker=engine.Engine('default',job,platform)
    run(worker.advance())
    assert job['status']=='stopped_at_deadline' and not any(c['write'] for c in platform.calls)


def test_clear_write_rate_limit_queries_before_allowing_another_attempt(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    job['creators']={profile(i)['creator_open_id']:profile(i) for i in range(50)}
    original=platform.call
    async def limited(path,**kwargs):
        if kwargs.get('write'):
            platform.calls.append({'path':path,**kwargs})
            return {'kind':'http_error','http_status':429,'code':36009002,'retry_after_seconds':1200}
        return await original(path,**kwargs)
    platform.call=limited
    worker=engine.Engine('default',job,platform)
    run(worker.dispatch(None,50,50));run(worker.reconcile())
    assert job['operation'] is None and job['write_retry_after']>=time.time()+1190
    run(worker.advance())
    assert len([c for c in platform.calls if c.get('write')])==1
    assert platform.calls[-1]['path']==COLLABORATIONS+'/search'


def test_known_existing_creators_are_removed_before_any_write(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    job['creators']={profile(i)['creator_open_id']:profile(i) for i in range(50)}
    payload={'name':'other-valid-collaboration','end_time':job['spec']['end_time'],'products':[{'id':'111','target_commission_rate':1500,'shop_ads_commission_rate':500}],'free_sample_rule':campaigns.SAMPLE,'creator_user_open_ids':['creator-0']}
    platform.groups['8888']=platform.detail('8888',payload)
    worker=engine.Engine('default',job,platform)
    assert run(worker.dispatch(None,50,50)) is False
    assert not any(c.get('write') for c in platform.calls)


def test_cancelled_parent_stops_background_invitations(setup,monkeypatch):
    platform,job,_,_=create_job(setup,monkeypatch)
    record=store.get('run-test','operation_run','default');record['status']='cancelled';store.save(record,'operation_run','default')
    worker=engine.Engine('default',job,platform);run(worker.advance())
    assert job['status']=='cancelled' and not any(c.get('write') for c in platform.calls)


def test_sealed_records_cannot_be_copied_into_another_workspace(setup,monkeypatch):
    _,job,_,_=create_job(setup,monkeypatch)
    with store.db(write=True) as conn:
        conn.execute(store.records.update().where(store.records.c.kind==campaigns.JOB,store.records.c.id==job['id']).values(shop='other-workspace'))
    with pytest.raises(ExecutionError):campaigns.status_data('other-workspace',job['id'])


def test_transport_fixed_endpoints_and_body_cannot_override_http_status():
    assert not allowed('POST','https://example.invalid/exfil',True)
    assert not allowed('POST',COLLABORATIONS,False)
    assert allowed('PUT',COLLABORATIONS+'/123',True)
    seen=[]
    def handle(request):
        seen.append(request)
        return httpx.Response(429,json={'code':36009002,'kind':'success','http_status':200,'message':'limited','data':{}},headers={'Retry-After':'60'})
    async def request():
        client=OfficialClient('default','11');client.cfg={'app_key':'test-key','app_secret':'private-test-secret'};client.tokens={'access_token':'private-test-access','refresh_token':'private-test-refresh','access_token_expire_in':time.time()+3600};client.shop={'cipher':'private-test-cipher'}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client.http=http
            result=await client.call(QUOTA)
            blocked=await client.call(COLLABORATIONS,method='POST',body={},write=True,write_deadline=time.time()-1)
        return result,blocked
    response,blocked=run(request())
    assert response['kind']=='http_error' and response['http_status']==429 and response['code']==36009002
    assert response['retry_after_seconds']==60 and len(seen)==1
    assert blocked['kind']=='not_sent'
