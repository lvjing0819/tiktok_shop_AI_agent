"""One durable, bounded campaign action per tick; ambiguous writes only reconcile."""
import copy
import random
import time
from uuid import uuid4
from app import store
from app import affiliate_campaigns as campaigns
from app.affiliate_transport import OfficialClient, SEARCH, QUOTA, ELIGIBILITY, COLLABORATIONS, PRODUCTS


class Review(Exception):pass


class Engine:
    def __init__(self,workspace,job,client):
        self.workspace,self.job,self.client=workspace,job,client
        self.spec=job['spec']

    def save(self):
        self.job['updated_at']=time.time()
        campaigns.save_record(campaigns.JOB,self.workspace,self.job['id'],self.job)

    def event(self,kind,**fields):
        with store.db(write=True) as conn:
            store.put(conn,'agent_event',{'id':str(uuid4()),'run_id':self.job['source_run'],'at':time.time(),'kind':kind,'campaign_id':self.job['id'],**fields},self.workspace)

    def sent(self):
        ids=[oid for group in self.job['groups'] for oid in group['creator_ids']]
        if len(ids)!=len(set(ids)):raise Review('已确认名单存在跨批次重复，停止写入并核对')
        return set(ids)

    async def call(self,path,**kwargs):
        if self.job['calls_used']>=self.spec['max_api_calls']:raise Review('任务达到已批准的平台调用预算')
        self.job['calls_used']+=1
        self.save()
        number=self.job['calls_used'];key=self.job['id']+':'+str(number)
        receipt={'request':{'path':path,**kwargs},'sent_at':time.time(),'outcome':'pending'}
        campaigns.save_record(campaigns.RECEIPT,self.workspace,key,receipt)
        response=await self.client.call(path,**kwargs)
        receipt.update(response=response,outcome='received')
        campaigns.save_record(campaigns.RECEIPT,self.workspace,key,receipt)
        if kwargs.get('write'):
            self.event('affiliate_write_response',method=kwargs.get('method'),http_status=response.get('http_status'),code=response.get('code'),request_id=response.get('request_id'))
        return response

    async def good(self,path,**kwargs):
        response=await self.call(path,**kwargs)
        if response.get('kind')!='success':raise campaigns.Upstream(response)
        return response

    def terms(self,detail):
        if int(detail['end_time'])!=int(self.spec['end_time']) or detail.get('free_sample_rule')!=campaigns.SAMPLE:raise Review('平台返回的截止日期或样品审核规则不符')
        products=detail.get('products',[])
        if len(products)!=1 or products[0]['id']!=self.spec['product_id']:raise Review('合作商品发生变化')
        product=products[0];commission=product.get('commission',{})
        if commission.get('rate')!=self.spec['standard_commission_rate'] or commission.get('shop_ads_commission_rate')!=self.spec['ads_commission_rate']:raise Review('平台返回的两种佣金与批准条件不符')
        if product.get('collaboration_status')!='NORMAL' or product.get('status')!='LIVE' or product.get('commission_effective_status')!='EFFECTIVE_ALL':raise Review('商品合作尚未确认有效')
        rows=detail.get('creators',[]);ids=[r['creator_open_id'] for r in rows]
        if len(ids)!=len(set(ids)) or len(ids)!=detail['creator_invited_count']:raise Review('达人详情不完整或重复')
        if any(r.get('selection_region')!=self.spec['market'] or r.get('collaboration_status')!='NORMAL' or r.get('product_effective_status')!='EFFECTIVE_ALL' for r in rows):raise Review('部分达人邀请尚未确认有效')
        return ids

    async def active_groups(self):
        rows=[];token=None;seen=set()
        while True:
            query={'page_size':100}
            if token:query['page_token']=token
            response=await self.good(COLLABORATIONS+'/search',method='POST',query=query,body={'collaboration_status':'VALID'})
            data=response['data'];rows.extend(data.get('target_collaborations',[]))
            token=data.get('next_page_token')
            if not token:
                if len(rows)!=data['total_count']:raise Review('有效合作分页未完整读取')
                return rows
            if token in seen:raise Review('有效合作分页游标重复')
            seen.add(token)

    async def existing(self):
        groups=await self.active_groups();cache=self.job.get('dedup_cache',{});fresh={};ids=set()
        for group in groups:
            old=cache.get(group['id'])
            if old is None or old['update_time']!=group.get('update_time'):
                response=await self.good(COLLABORATIONS+'/'+group['id']);detail=response['data']['target_collaboration']
                if len(detail['creators'])!=detail['creator_invited_count']:raise Review('原有效合作达人名单被截断')
                current=[]
                if any(p['id']==self.spec['product_id'] and p.get('collaboration_status')!='DELETED' for p in detail['products']):
                    current=[r['creator_open_id'] for r in detail['creators'] if r.get('collaboration_status')!='DELETED']
                old={'update_time':group.get('update_time'),'creator_ids':current}
            fresh[group['id']]=old;ids.update(old['creator_ids'])
        self.job['dedup_cache']=fresh
        self.job['existing_creator_ids']=sorted(ids)
        return ids

    def candidates(self):
        ignored=self.sent()|set(self.job.get('existing_creator_ids',[]))|set(self.job['excluded'])
        return [r for oid,r in self.job['creators'].items() if oid not in ignored]

    async def search(self):
        search=self.job['search'];now=time.time()
        if search.get('next_at',0)>now:
            self.job.update(status='waiting_candidates',next_at=search['next_at']);return
        if search.get('exhausted_at'):
            if now-search['exhausted_at']<3600:
                self.job.update(status='waiting_candidates',next_at=search['exhausted_at']+3600);return
            search.clear()  # Same approved filters; globally retained IDs still deduplicate.
        body={'follower_demographics':{'count_range':{'count_ge':self.spec['minimum_followers'],'count_le':-1}},'category':[{'parent_category_id':self.spec['category_id'],'child_category_id_list':self.spec['category_child_ids']}]}
        query={'page_size':20}
        if search.get('page_token'):
            query['page_token']=search['page_token'];body['search_key']=search['search_key']
        response=await self.call(SEARCH,method='POST',query=query,body=body)
        if response.get('kind')!='success':
            if response.get('http_status')==429 or response.get('code')==36009002:
                failures=search.get('rate_failures',0)+1
                delay=max(min(900,360*2**min(failures,10))+random.uniform(1,5),response.get('retry_after_seconds') or 0)
                search.update(rate_failures=failures,next_at=now+delay)
                self.job.update(status='waiting_api',next_at=now+delay)
                self.error(response);return
            message=str(response.get('message','')).lower()
            if response.get('code')==98001004 and 'search_key' in message and 'expir' in message:
                search.clear();search['next_at']=now+360
                self.job.update(status='waiting_candidates',next_at=now+360);return
            raise campaigns.Upstream(response)
        data=response['data'];sent=self.sent()
        for row in data.get('creators',[]):
            oid=row.get('creator_open_id')
            if not oid:raise Review('搜索返回缺少达人唯一标识')
            if oid in sent:continue
            if type(row.get('follower_count'))is not int or row['follower_count']<self.spec['minimum_followers'] or row.get('selection_region')!=self.spec['market'] or self.spec['category_id'] not in row.get('category_ids',[]):
                self.job['excluded'][oid]={'reason':'search_conditions_not_verified'};continue
            self.job['creators'][oid]={k:row.get(k) for k in ('creator_open_id','username','nickname','follower_count','selection_region','category_ids')}
            self.job['creators'][oid]['checked_at']=now
        token=data.get('next_page_token')
        if token and token in search.get('seen_tokens',[]):raise Review('达人分页游标循环，未扩大搜索条件')
        if token:search.setdefault('seen_tokens',[]).append(token)
        search.update(page_token=token,search_key=data.get('search_key'),next_at=now+360+random.uniform(1,5),rate_failures=0)
        if not token:search['exhausted_at']=now
        self.job.update(status='running',next_at=now)

    def error(self,response):
        self.job['errors']=(self.job['errors']+[{'at':time.time(),**{k:response.get(k) for k in ('kind','http_status','code','request_id','error_type','causes')},'message':str(response.get('message',''))[:500]}])[-30:]

    async def reconcile(self):
        operation=self.job['operation'];cid=operation.get('collaboration_id')
        if not cid:
            groups=await self.active_groups();matches=[r['id'] for r in groups if r['name']==operation['payload']['name']]
            if len(matches)>1:raise Review('唯一合作名称匹配多条，禁止重发')
            if not matches:
                outcome=operation.get('response') or {}
                if outcome.get('http_status')==429 or outcome.get('code')==36009002:
                    self.job['operation']=None
                    self.job['write_retry_after']=time.time()+max(900,outcome.get('retry_after_seconds') or 0)
                    self.job.update(status='waiting_api',next_at=self.job['write_retry_after'])
                    return False
                if outcome.get('kind')=='business_error' and outcome.get('code') not in (36009003,36009007):
                    raise Review('平台明确拒绝邀请（code='+str(outcome.get('code'))+'），请确认记录中的平台限制；不会自动改日期或筛选条件')
                self.job.update(status='reconciling',next_at=time.time()+120);return False
            cid=matches[0];operation['collaboration_id']=cid
        response=await self.good(COLLABORATIONS+'/'+cid)
        detail=response['data']['target_collaboration'];actual=self.terms(detail)
        if detail['name']!=operation['payload']['name']:raise Review('合作名称与原写入意图不符，停止核对')
        outcome=operation.get('response') or {}
        if operation['kind']=='update' and set(actual)==set(operation.get('previous_ids',[])) and (outcome.get('http_status')==429 or outcome.get('code')==36009002):
            self.job['operation']=None;self.job['write_retry_after']=time.time()+max(900,outcome.get('retry_after_seconds') or 0)
            self.job.update(status='waiting_api',next_at=self.job['write_retry_after']);return False
        requested=set(operation['payload']['creator_user_open_ids'])
        if not set(actual)<=requested or not set(operation.get('previous_ids',[]))<=set(actual):raise Review('合作名单存在预期外变化，禁止覆盖')
        group=next((g for g in self.job['groups'] if g['id']==cid),None)
        prior=self.sent()
        if group is None:
            group={'id':cid,'name':detail['name'],'creator_ids':[],'allocated_size':operation['allocated_size']}
            self.job['groups'].append(group)
        if (set(actual)-set(group['creator_ids']))&(prior-set(group['creator_ids'])):raise Review('同一达人在本任务其他批次已确认成功')
        group.update(creator_ids=actual,verified_at=time.time(),request_id=response['request_id'])
        self.job['confirmed_unique_invites']=len(self.sent())
        missing=requested-set(actual)
        if missing:
            result=(operation.get('response') or {}).get('data') or {}
            failed=result.get('update_failed') or {}
            rejected=set(result.get('invalid_open_id_list',[]))|set(failed.get('add_creator_open_ids',[]))|set(failed.get('invalid_open_id_list',[]))
            if not missing<=rejected:
                self.job.update(status='reconciling',next_at=time.time()+120);return False
            for oid in missing:self.job['excluded'][oid]={'reason':'platform_rejected_creator'}
        self.event('affiliate_invites_verified',collaboration_id=cid,count=len(actual),confirmed_total=self.job['confirmed_unique_invites'],request_id=response['request_id'])
        self.job['operation']=None;self.job.update(status='running',next_at=time.time())
        return True

    def allocation(self):
        target=self.spec.get('target_count')
        sizes=campaigns.batch_sizes(target) if target else []
        for group in self.job['groups']:
            needed=group['allocated_size'] if target else 48
            if len(group['creator_ids'])<needed:return group,needed-len(group['creator_ids']),group['allocated_size']-len(group['creator_ids'])
        if target:
            index=len(self.job['groups'])
            if index>=len(sizes):return None,0,0
            return None,sizes[index],sizes[index]
        return None,48,50

    def can_write(self):
        now=time.time()
        head=store.get(self.job['id'],campaigns.JOB,self.workspace)
        run=store.get(self.job['source_run'],'operation_run',self.workspace)
        if not head or head.get('cancel_requested') or not run or run.get('status') in ('cancelled','rejected') or run.get('revision')!=self.job['run_revision'] or run.get('plan_hash')!=self.job['plan_hash']:
            self.job['status']='cancelled';return False
        if now>=self.spec['stop_at_epoch']:
            incomplete=any(len(g['creator_ids'])<48 for g in self.job['groups'])
            unmet=self.spec.get('target_count') and len(self.sent())<self.spec['target_count']
            self.job['status']='stopped_at_deadline' if incomplete or unmet else 'completed'
            return False
        return True

    async def dispatch(self,group,minimum,maximum):
        existing=await self.existing()
        available=self.candidates()
        if len(available)<minimum:return False
        rows=available[:maximum];previous=[];detail=None
        if group:
            response=await self.good(COLLABORATIONS+'/'+group['id']);detail=response['data']['target_collaboration'];previous=self.terms(detail)
            if set(previous)!=set(group['creator_ids']):raise Review('原合作已被其他操作修改，请确认后再补齐')
        quota_result=await self.good(QUOTA);quota=quota_result['data'].get('data',quota_result['data'])
        if quota.get('shop_id')!=self.spec['shop_id']:raise Review('额度店铺与批准店铺不符')
        if not quota.get('unlimited'):
            remaining=int(quota['quota_sum'])-int(quota['quota_use'])
            if remaining<minimum:
                self.job.update(status='waiting_api',next_at=time.time()+600);return False
            rows=rows[:remaining]
        product_result=await self.good(PRODUCTS+'/'+self.spec['product_id'])
        product=product_result['data'].get('product',product_result['data'])
        if product.get('status')!='ACTIVATE':raise Review('批准商品已不在上架状态')
        eligibility=await self.good(ELIGIBILITY,method='POST',body={'creator_infos':[{'creator_open_id':r['creator_open_id']} for r in rows]})
        facts=eligibility['data'];byid={r['creator_open_id']:r for r in facts['creator_eligibility_results']}
        if set(byid)!={r['creator_open_id'] for r in rows}:raise Review('达人资格返回不完整')
        for oid,fact in byid.items():
            if fact.get('is_blocked') is True or fact.get('is_creator_follower_count_threshold_met') is not True:self.job['excluded'][oid]={'reason':'platform_ineligible'}
        if any(r['creator_open_id'] in self.job['excluded'] for r in rows):return False
        if facts.get('is_batch_quota_consumable') is not True or any(r.get('is_creator_level_quota_available') is not True for r in byid.values()):
            self.job.update(status='waiting_api',next_at=time.time()+600);return False
        ids=previous+[r['creator_open_id'] for r in rows]
        if not 48<=len(ids)<=50 or len(ids)!=len(set(ids)):raise Review('批次人数或去重校验失败')
        if self.spec.get('target_count') and len(self.sent())+len(ids)-len(previous)>self.spec['target_count']:raise Review('该批将超过已批准的成功人数上限')
        if self.spec['max_api_calls']-self.job['calls_used']<10:raise Review('平台调用预算不足以保留写后核验，停止新写入')
        if detail:
            name=detail['name'];kind='update';path=COLLABORATIONS+'/'+group['id'];method='PUT'
            products=[{'id':self.spec['product_id'],'commission_rate':self.spec['standard_commission_rate'],'target_ad_commission_rate':self.spec['ads_commission_rate']}]
        else:
            name='AFF_'+self.job['id'][:10]+'_'+str(len(self.job['groups'])+1)+'_'+uuid4().hex[:6]
            kind='create';path=COLLABORATIONS;method='POST'
            products=[{'id':self.spec['product_id'],'target_commission_rate':self.spec['standard_commission_rate'],'shop_ads_commission_rate':self.spec['ads_commission_rate']}]
        payload={'name':name,'end_time':self.spec['end_time'],'products':products,'creator_user_open_ids':ids,'seller_contact_info':{'email':self.spec['contact_email']},'free_sample_rule':campaigns.SAMPLE}
        if not detail:payload.update(message=self.spec['message'],sample_fulfillment_content_type='NO_PREFERENCE')
        if not self.can_write():return False
        operation={'kind':kind,'payload':payload,'previous_ids':previous,'allocated_size':len(ids),'created_at':time.time(),'eligibility_request_id':eligibility['request_id']}
        if detail:operation['collaboration_id']=group['id']
        self.job['operation']=operation;self.job['status']='reconciling';self.save()
        self.event('affiliate_write_started',method=method,payload_hash=campaigns.fingerprint(payload),requested_new_creators=len(rows),existing_creators=len(previous))
        # No automatic write retry: every started attempt has a durable intent first.
        response=await self.call(path,method=method,body=payload,write=True,write_deadline=self.spec['stop_at_epoch'])
        if response.get('kind')=='not_sent':
            self.job['operation']=None;self.job['status']='stopped_at_deadline';self.save();return False
        operation['response']=response
        cid=(response.get('data') or {}).get('target_collaboration',{}).get('id')
        if cid:operation['collaboration_id']=cid
        self.job['next_at']=time.time()+5;self.save()
        if response.get('kind') not in ('success','network_error') and response.get('http_status',200)<500 and response.get('code') not in (36009003,36009007):
            # Even explicit rejections query the platform before deciding whether
            # another attempt is safe. Never infer a success from HTTP alone.
            self.error(response)
        return True

    async def advance(self):
        if self.job.get('operation'):
            if time.time()>self.spec['stop_at_epoch']+300:raise Review('截止时仍有写入结果未明确，需只读核对，禁止重发')
            await self.reconcile();return
        if not self.can_write():return
        if self.job.get('write_retry_after',0)>time.time():
            self.job.update(status='waiting_api',next_at=self.job['write_retry_after']);return
        group,minimum,maximum=self.allocation()
        if not minimum:
            self.job['status']='completed';return
        if len(self.candidates())>=minimum:
            if await self.dispatch(group,minimum,maximum):return
            if self.job['status'] in ('waiting_api','cancelled','completed'):return
        await self.search()


async def advance(workspace,key):
    job=campaigns.load(campaigns.JOB,workspace,key)
    if job['status'] not in campaigns.ACTIVE:return job
    try:
        async with OfficialClient(workspace,job['spec']['shop_id'],job['spec']['connection_id']) as client:
            engine=Engine(workspace,job,client)
            try:await engine.advance()
            except campaigns.Upstream as error:
                engine.error(error.value)
                if error.value.get('kind') in ('network_error','http_error') and (error.value.get('http_status') or 500)>=429:
                    job.update(status='waiting_api',next_at=time.time()+max(300,error.value.get('retry_after_seconds') or 0))
                else:raise Review('平台业务返回异常，请先核对记录，不会自动重发写入') from None
            engine.save()
    except Review as error:
        job.update(status='needs_review',review_reason=str(error),updated_at=time.time())
        campaigns.save_record(campaigns.JOB,workspace,key,job)
    except Exception as error:
        from app.tool_registry import ExecutionError
        from app.shop_api import ShopError
        reason=str(error) if isinstance(error,(ExecutionError,ShopError)) else '执行器异常；已保留断点和写入意图，请核对后恢复'
        job.update(status='needs_review',review_reason=reason,updated_at=time.time())
        campaigns.save_record(campaigns.JOB,workspace,key,job)
    return job
