"""Reusable, bounded Affiliate campaigns; no shop or product is built into the flow."""
import csv
import hashlib
import io
import json
import re
import time
import unicodedata
from datetime import datetime, time as day_time, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app import store, shop_api as api, shop_read
from app.affiliate_transport import OfficialClient, PRODUCTS, COLLABORATIONS, QUOTA
from app.tool_registry import ExecutionError

DRAFT='affiliate_draft'
JOB='affiliate_campaign'
RECEIPT='affiliate_receipt'
MAX_CALLS=1500
VERSION='1.0.0'
SAMPLE={'has_free_sample':True,'is_sample_approval_exempt':False,'use_product_sample_setting':False}
ACTIVE={'queued','running','waiting_api','waiting_candidates','reconciling'}


class Request(BaseModel):
    model_config=ConfigDict(extra='forbid')
    shop_id:str=Field(pattern=r'^[0-9]{1,40}$')
    seller_sku:str|None=Field(default=None,min_length=1,max_length=100)
    product_id:str|None=Field(default=None,pattern=r'^[0-9]{1,40}$')
    market:str=Field(pattern=r'^[A-Z]{2}$')
    category_name:str=Field(default='女装及内衣',min_length=1,max_length=120)
    minimum_followers:int=Field(default=10001,ge=10001,le=2_000_000_000)
    standard_commission_rate:int=Field(default=1500,ge=100,le=8000)
    ads_commission_rate:int=Field(default=500,ge=0,le=8000)
    invitation_end_date:str=Field(default='2029-12-09',pattern=r'^\d{4}-\d{2}-\d{2}$')
    shop_timezone:str|None=Field(default=None,max_length=100)
    target_count:int|None=Field(default=None,ge=48,le=100000)
    stop_at:datetime|None=None
    contact_email:str|None=Field(default=None,max_length=254)
    message:str|None=Field(default=None,min_length=1,max_length=1000)

    @model_validator(mode='after')
    def bounds(self):
        if bool(self.seller_sku)==bool(self.product_id):raise ValueError('必须且只能指定商家SKU或平台商品ID之一')
        if self.target_count is None and self.stop_at is None:raise ValueError('必须指定邀请人数或带时区的停止时间')
        if self.stop_at and self.stop_at.utcoffset() is None:raise ValueError('停止时间必须包含时区')
        if self.target_count and not batch_sizes(self.target_count):raise ValueError('该人数无法分成每批48至50人，请确认目标人数')
        if self.contact_email and not email_ok(self.contact_email):raise ValueError('联系邮箱格式无效')
        return self


def batch_sizes(count):
    number=(count+49)//50
    if count<48*number:return []
    sizes=[48]*number
    remaining=count-48*number
    for i in range(number):
        extra=min(2,remaining);sizes[i]+=extra;remaining-=extra
    return sizes


def email_ok(value):return isinstance(value,str) and bool(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',value))


def fingerprint(value):return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def encrypt(value):return api.cipher().encrypt(json.dumps(value,ensure_ascii=False).encode()).decode()


def decrypt(value):
    try:return json.loads(api.cipher().decrypt(value.encode()))
    except Exception:raise ExecutionError('无法读取达人任务，请使用原有安全存储密钥') from None


def seal_record(kind,workspace,key,value):
    return encrypt({'service':'affiliate_campaign','workspace':workspace,'kind':kind,'id':key,'value':value})


def unseal_record(kind,workspace,key,sealed):
    envelope=decrypt(sealed)
    if any(envelope.get(k)!=v for k,v in {'service':'affiliate_campaign','workspace':workspace,'kind':kind,'id':key}.items()):raise ExecutionError('达人记录的工作区或身份绑定不匹配')
    return envelope['value']


def save_record(kind,workspace,key,value,ctx=None):
    public={k:value[k] for k in ('status','next_at','created_at','updated_at','source_run') if k in value}
    with store.db(write=True) as conn:
        if ctx and ctx.get('assert_current'):ctx['assert_current'](conn)
        old=store.get(key,kind,workspace,conn)
        store.put(conn,kind,{'id':key,**public,'cancel_requested':bool((old or {}).get('cancel_requested')),'sealed':seal_record(kind,workspace,key,value)},workspace)


def load(kind,workspace,key):
    row=store.get(key,kind,workspace)
    if not row:raise ExecutionError('达人任务不存在或不属于当前工作区')
    value=unseal_record(kind,workspace,key,row['sealed']);value['cancel_requested']=row.get('cancel_requested',False)
    return value


def result(data,summary,verified=False,status='completed',evidence=None):
    return {'status':status,'data':data,'summary':summary,'data_verified':verified,'evidence':evidence or []}


class Upstream(Exception):
    def __init__(self,value):self.value=value


async def good(client,path,**kwargs):
    response=await client.call(path,**kwargs)
    if response.get('kind')!='success':raise Upstream(response)
    return response


def normalize(value):return unicodedata.normalize('NFKC',value).strip().casefold().replace('女装及内衣','女装和内衣')


async def prepare(ctx,args):
    try:request=Request.model_validate(args)
    except ValueError as error:raise ExecutionError('邀请参数无效：'+str(error).split('\n')[0]) from None
    now=time.time()
    stop=request.stop_at.timestamp() if request.stop_at else now+86400
    if not now<stop<=now+86400:raise ExecutionError('停止时间必须在未来24小时内；不能自动延长已批准任务')
    sources=[]
    try:
        async with OfficialClient(ctx['workspace'],request.shop_id) as client:
            shops=await good(client,'/authorization/202309/shops')
            matches=[s for s in shops['data']['shops'] if s['id']==request.shop_id and s.get('region')==request.market]
            if len(matches)!=1:return result({},'授权店铺或市场未唯一匹配，请确认。',status='waiting_input')
            sources.append(shops['request_id'])
            if request.seller_sku:
                found=await good(client,PRODUCTS+'/search',method='POST',query={'page_size':100},body={'seller_skus':[request.seller_sku]})
                rows=found['data'].get('products',[]);sources.append(found['request_id'])
                if len(rows)!=1 or found['data'].get('total_count',len(rows))!=1 or found['data'].get('next_page_token'):
                    return result({'product_choices':[{'id':r['id'],'title':r.get('title')} for r in rows]},'未唯一匹配商品，请选择平台商品ID；不会把商家SKU当成商品ID。',True,status='waiting_input')
                product_id=rows[0]['id']
            else:product_id=request.product_id
            response=await good(client,PRODUCTS+'/'+product_id);sources.append(response['request_id'])
            product=response['data'].get('product',response['data'])
            if product.get('status')!='ACTIVATE':return result({'product_id':product_id},'商品未处于可推广的上架状态，请先确认。',True,status='waiting_input')
            zone=request.shop_timezone or shop_read.MARKET_ZONES.get(request.market)
            try:
                end_date=datetime.strptime(request.invitation_end_date,'%Y-%m-%d').date()
                ending=datetime.combine(end_date,day_time(23,59,59),ZoneInfo(zone)).timestamp()
            except (ValueError,TypeError,ZoneInfoNotFoundError):raise ExecutionError('需要有效的店铺当地时区及邀请截止日期') from None
            if ending<=now:raise ExecutionError('邀请截止日期已过期，请确认新日期')
            categories=await good(client,'/product/202309/categories',query={'locale':'zh-CN','category_version':'v2' if request.market=='US' else 'v1'})
            rows=categories['data']['categories'];sources.append(categories['request_id'])
            choices=[r for r in rows if normalize(r.get('local_name',''))==normalize(request.category_name)]
            if len(choices)!=1:return result({'category_choices':[{'id':r['id'],'name':r.get('local_name')} for r in rows if r.get('parent_id')=='0']},'实际类目树未唯一匹配，请确认类目。',True,status='waiting_input')
            category=choices[0];children=[r['id'] for r in rows if r.get('parent_id')==category['id']]
            if not children:return result({'category_id':category['id']},'此流程需要平台搜索支持的父类目及其真实子类目，请确认。',True,status='waiting_input')
            quota=await good(client,QUOTA);sources.append(quota['request_id'])
            q=quota['data'].get('data',quota['data'])
            if q.get('shop_id')!=request.shop_id:raise ExecutionError('邀请额度返回的店铺不匹配')
            email=request.contact_email
            if not email:
                token=None;seen_tokens=set()
                while not email:
                    query={'page_size':100}
                    if token:query['page_token']=token
                    active=await good(client,COLLABORATIONS+'/search',method='POST',query=query,body={'collaboration_status':'VALID'})
                    sources.append(active['request_id'])
                    for group in active['data'].get('target_collaborations',[]):
                        detail=await good(client,COLLABORATIONS+'/'+group['id']);sources.append(detail['request_id'])
                        value=detail['data']['target_collaboration']
                        if any(p['id']==product_id and p.get('collaboration_status')!='DELETED' for p in value['products']):
                            possible=value.get('seller_contact_info',{}).get('email')
                            if email_ok(possible):email=possible;break
                    token=active['data'].get('next_page_token')
                    if not token:break
                    if token in seen_tokens:raise ExecutionError('店铺合作分页游标重复，停止联系邮箱预检')
                    seen_tokens.add(token)
                if not email:return result({'product_id':product_id},'没有找到同店同商品可复用的业务邮箱，请提供业务联系邮箱；不要发送密钥。',True,status='waiting_input')
            message=request.message or ('Hola, te invitamos a colaborar con nuestra tienda para promocionar este producto. Muestra gratuita sujeta a aprobación del vendedor. Revisa la invitación si te interesa.' if request.market=='MX' else 'We invite you to collaborate on this product. A free sample is subject to seller approval. Please review the invitation if interested.')
            spec={**request.model_dump(mode='json'),'product_id':product_id,'product_title':product.get('title',''),'shop_name':matches[0].get('name',''),'shop_timezone':zone,'end_time':str(int(ending)),'stop_at_epoch':stop,'category_id':category['id'],'category_child_ids':children,'category_actual_name':category['local_name'],'contact_email':email,'message':message,'connection_id':client.connection_id,'minimum_batch_size':48,'maximum_batch_size':50,'free_sample_rule':SAMPLE,'max_api_calls':MAX_CALLS}
    except Upstream as failure:
        value=failure.value
        return result({'failure_kind':value.get('kind'),'http_status':value.get('http_status'),'code':value.get('code'),'request_id':value.get('request_id')},'预检尚未完成，未发送邀请；请按网络、HTTP或平台业务错误处理。',status='blocked')
    key=fingerprint([ctx['workspace'],ctx['operation_id'],'affiliate.prepare'])
    draft={'spec':spec,'hash':fingerprint(spec),'revision':1,'source_run':ctx['run_id'],'status':'prepared','created_at':now,'expires_at':now+900,'request_ids':sources}
    save_record(DRAFT,ctx['workspace'],key,draft,ctx)
    public={k:v for k,v in spec.items() if k not in ('connection_id','category_child_ids')}
    return result({'draft_id':key,'revision':1,'draft_hash':draft['hash'],'terms':public,'invitations_sent':0},'已完成实时预检并冻结邀请条件；尚未发送，启动需审批这些条件。',True,evidence=[{'service':'tiktok_shop','request_id':rid} for rid in sources])


async def start(ctx,args):
    workspace=ctx['workspace'];draft=load(DRAFT,workspace,args['draft_id'])
    if draft['hash']!=args['draft_hash'] or draft['revision']!=args['revision'] or draft['hash']!=fingerprint(draft['spec']):raise ExecutionError('邀请草案版本或条件已变化，请重新确认')
    key=fingerprint([workspace,ctx['operation_id'],'affiliate.invite'])
    old=store.get(key,JOB,workspace)
    if old:return result(status_data(workspace,key),'已复用原邀请任务，不会再次启动同一任务。')
    if draft['expires_at']<time.time() or draft['spec']['stop_at_epoch']<=time.time():raise ExecutionError('邀请预检已过期，请重新预检并确认')
    if not ctx.get('assert_current'):raise ExecutionError('邀请必须通过已审批的运营任务启动')
    with store.db(write=True) as conn:
        run=ctx['assert_current'](conn)
        approval=run.get('approval') or {}
        if not approval.get('approved') or approval.get('revision')!=run['revision'] or approval.get('plan_hash')!=run['plan_hash']:raise ExecutionError('邀请任务尚未获得当前计划审批')
        from app.harness import digest
        binding=digest([run['plan_hash'],ctx['step_id'],'affiliate.invite',VERSION,args])
        if approval.get('resolved_writes',{}).get(ctx['step_id'])!=binding:raise ExecutionError('邀请草案及冻结参数尚未审批')
        for row in conn.execute(store.records.select().where(store.records.c.kind==JOB,store.records.c.shop==workspace)).mappings():
            other=json.loads(row['payload'])
            if other.get('status') in ACTIVE:
                data=unseal_record(JOB,workspace,other['id'],other['sealed'])
                if data['spec']['shop_id']==draft['spec']['shop_id'] and data['spec']['product_id']==draft['spec']['product_id']:raise ExecutionError('该店铺与商品已有活动邀请任务，请查询原任务')
        job={'id':key,'spec':draft['spec'],'source_run':ctx['run_id'],'run_revision':run['revision'],'plan_hash':run['plan_hash'],'status':'queued','created_at':time.time(),'updated_at':time.time(),'next_at':0,'calls_used':0,'groups':[],'creators':{},'excluded':{},'search':{},'operation':None,'confirmed_unique_invites':0,'errors':[],'source_draft_id':args['draft_id']}
        store.put(conn,JOB,{'id':key,'status':'queued','source_run':ctx['run_id'],'created_at':job['created_at'],'next_at':0,'cancel_requested':False,'sealed':seal_record(JOB,workspace,key,job)},workspace)
        store.put(conn,'agent_event',{'id':str(uuid4()),'run_id':ctx['run_id'],'at':time.time(),'kind':'affiliate_campaign_authorized','campaign_id':key,'draft_hash':draft['hash']},workspace)
    return result(status_data(workspace,key),'邀请任务已排入后台；启动不代表邀请成功，请用affiliate.status查看平台核实的数量。')


def status_data(workspace,key):
    job=load(JOB,workspace,key)
    own={oid for g in job['groups'] for oid in g['creator_ids']}
    skipped=(set(job['creators'])&set(job.get('existing_creator_ids',[])))-own
    return {'campaign_id':key,'state':job['status'],'confirmed_unique_invites':job['confirmed_unique_invites'],'invitations_completed':job['status']=='completed','stop_at':datetime.fromtimestamp(job['spec']['stop_at_epoch'],timezone.utc).isoformat(),'collaborations':[{'id':g['id'],'name':g['name'],'count':len(g['creator_ids'])} for g in job['groups']],'underfilled_batches':[g['id'] for g in job['groups'] if len(g['creator_ids'])<48],'pending_reconciliation':bool(job.get('operation')),'calls_used':job['calls_used'],'next_at':job.get('next_at'),'review_reason':job.get('review_reason'),'skipped_existing':len(skipped),'skipped_ineligible':len(job['excluded']),'errors':job['errors'][-10:],'csv_download_url':'/api/affiliate/campaigns/'+key+'/creators.csv'}


async def status(ctx,args):return result(status_data(ctx['workspace'],args['campaign_id']),'已读取任务回执；成功数量仅包含已通过平台详情核实的去重邀请。',True)


def csv_data(workspace,key):
    job=load(JOB,workspace,key);out=io.StringIO(newline='')
    writer=csv.writer(out);writer.writerow(['shop_id','product_id','collaboration_id','collaboration_name','creator_open_id','username','nickname','follower_count','followers_checked_at'])
    for group in job['groups']:
        for oid in group['creator_ids']:
            row=job['creators'][oid]
            # Neutralize spreadsheet formula cells; canonical API values remain sealed.
            def cell(v):return "'"+v if isinstance(v,str) and v.startswith(('=','+','-','@','\t','\r')) else v
            writer.writerow([job['spec']['shop_id'],job['spec']['product_id'],group['id'],group['name'],oid,cell(row['username']),cell(row.get('nickname','')),row['follower_count'],row['checked_at']])
    return out.getvalue().encode('utf-8-sig')
