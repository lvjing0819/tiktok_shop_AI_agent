"""Native affiliate orders; order PK, lossless attribution arrays, no guessed line IDs."""
import copy
from app.database_update_rules import RULES
import json
import time
from collections import Counter
from sqlalchemy import Table, Column, String, Text, BigInteger, Float, Integer, JSON, Index, select, update
from app import store, order_ledger as raw

TABLE_NAME = 'platform_affiliate_orders_v1'
ENDPOINT = '/affiliate_seller/202410/orders/search'
POLICY = 'affiliate-native-orders-2026-12-13-v1'
orders = Table(TABLE_NAME, store.metadata,
    Column('workspace', String(64), primary_key=True), Column('shop_id', String(40), primary_key=True),
    Column('order_id', String(40), primary_key=True), Column('create_time', BigInteger, nullable=False),
    Column('delivery_time', BigInteger), Column('status', String(80)),
    Column('skus', JSON, nullable=False), Column('sku_ids', JSON, nullable=False),
    Column('product_ids', JSON, nullable=False), Column('creator_usernames', JSON, nullable=False),
    Column('settlement_statuses', JSON, nullable=False), Column('attribution_count', Integer, nullable=False),
    Column('sealed', Text, nullable=False), Column('content_hash', String(64), nullable=False),
    Column('request_ids', JSON, nullable=False), Column('observed_at', Float, nullable=False),
    Column('last_checked_at', Float, nullable=False))
Index('ix_affiliate_order_created', orders.c.workspace, orders.c.shop_id, orders.c.create_time)
NAMES = {'workspace':'工作区ID','shop_id':'店铺ID','order_id':'订单ID','create_time':'订单创建时间',
    'delivery_time':'订单送达时间','status':'API订单状态（未返回时为空）','skus':'完整联盟归因明细列表',
    'sku_ids':'SKU标识列表','product_ids':'商品标识列表','creator_usernames':'达人用户名列表',
    'settlement_statuses':'SKU结算状态列表','attribution_count':'归因明细条数（非商品件数）',
    'sealed':'加密的完整订单原文','content_hash':'业务内容校验值','request_ids':'平台请求ID列表',
    'observed_at':'当前版本首次保存时间','last_checked_at':'最近API回读核验时间'}
SKU_NAMES = {'sku_id':'SKU标识','product_id':'商品标识','sku_name':'SKU名称','seller_sku':'商家SKU编码',
    'creator_username':'达人用户名','settlement_status':'SKU结算状态','quantity':'商品数量',
    'content_type':'归因内容类型','content_id':'归因内容标识','open_collaboration_id':'公开合作ID',
    'target_collaboration_id':'定向合作ID','campaign_id':'合作伙伴活动ID','price':'商品销售价格',
    'commission_model':'佣金模式','commission_tier_setting':'阶梯佣金设置','commission_rate':'标准佣金率（百分之一百分点）',
    'partner_commission_rate':'合作伙伴佣金率','shop_ads_commission_rate':'广告佣金率',
    'estimated_commission_base':'预估佣金基数','actual_commission_base':'实际佣金基数',
    'estimated_paid_commission':'预估标准佣金','actual_paid_commission':'实际标准佣金',
    'estimated_paid_shop_ads_commission':'预估广告佣金','actual_paid_shop_ads_commission':'实际广告佣金',
    'estimated_paid_partner_commission':'预估合作伙伴佣金','actual_paid_partner_commission':'实际合作伙伴佣金',
    'estimated_cofunded_creator_bonus_amount':'预估共同出资达人奖励','actual_cofunded_creator_bonus_amount':'实际共同出资达人奖励',
    'fully_return':'是否全部退货退款','is_carousel':'是否图文轮播归因','amount':'金额原文','currency':'币种'}
ERRORS = {'AFFILIATE_ORDER_CHANGED':'同一联盟订单的API数据发生变化，原值未覆盖。',
    'AFFILIATE_ORDER_MISSING':'本次完整查询未返回已保存的联盟订单，未删除原值。',
    'AFFILIATE_PAGE_INVALID':'联盟订单分页或返回结构无法验证，未作为完整数据入库。'}


class CaptureError(ValueError): pass


def normalized(value):
    value=copy.deepcopy(value)
    value['skus']=sorted(value['skus'],key=raw.encoded)
    return value


def assemble(pages, lo, hi):
    """Do not conflate SKU IDs, invent native line IDs, or discard repeated attribution."""
    grouped={};expected=None;count=0;tokens=set();refs=[]
    if not pages:raise CaptureError('没有实时API页面')
    for i,page in enumerate(pages):
        response=page['response']
        if response.get('code')!=0:raise CaptureError('未收到平台成功响应')
        data=response.get('data')
        if not isinstance(data,dict):raise CaptureError('联盟返回缺少data')
        total=data.get('total_count')
        if isinstance(total,bool) or not isinstance(total,int) or total<0:raise CaptureError('联盟分页总数缺失')
        if expected is not None and expected!=total:raise CaptureError('分页过程中总数发生变化')
        expected=total
        rows=data.get('orders')
        following=data.get('next_page_token') or ''
        if rows is None and (total==0 or i>0 and not following and total==count):rows=[]
        if not isinstance(rows,list):raise CaptureError('联盟订单列表缺失')
        refs.append(response.get('request_id'))
        for order in rows:
            if not isinstance(order,dict):raise CaptureError('订单结构无效')
            oid=raw.identifier(order.get('id'),'联盟订单ID')
            created=order.get('create_time')
            if isinstance(created,bool) or not isinstance(created,int) or not lo<=created<hi:raise CaptureError('订单创建时间缺失或越界')
            entries=order.get('skus')
            if not isinstance(entries,list) or not entries:raise CaptureError('联盟订单没有有效归因明细')
            for entry in entries:
                if not isinstance(entry,dict):raise CaptureError('联盟归因明细无效')
                raw.identifier(entry.get('sku_id'),'联盟SKU ID')
                quantity=entry.get('quantity')
                if isinstance(quantity,bool) or not isinstance(quantity,int) or quantity<0:raise CaptureError('联盟数量无效')
            header={k:v for k,v in order.items() if k!='skus'}
            if oid in grouped and {k:v for k,v in grouped[oid].items() if k!='skus'}!=header:
                raise CaptureError('跨页同一订单的公共信息变化')
            grouped.setdefault(oid,{**header,'skus':[]})['skus'].extend(copy.deepcopy(entries));count+=len(entries)
        if following:
            if following in tokens:raise CaptureError('分页游标循环')
            tokens.add(following)
            if i==len(pages)-1:raise CaptureError('分页尚未结束')
        elif i!=len(pages)-1:raise CaptureError('终止页后仍有页面')
    if count!=expected:raise CaptureError('归因明细数量与平台total_count不一致')
    for value in grouped.values():
        if any(n>1 for n in Counter(raw.encoded(s) for s in value['skus']).values()):
            raise CaptureError('API返回完全相同的重复归因明细；保留原文待确认，未擅自去重')
    return grouped,[r for r in refs if r],count


def decision(conn,workspace,shop_id,code,key,evidence):
    identity=raw.digest([workspace,shop_id,code,key,{k:v for k,v in evidence.items() if k!='read_id'}])
    previous=store.get(identity,'affiliate_order_decision',workspace,conn)
    if not previous:
        store.put(conn,'affiliate_order_decision',{'id':identity,'shop_id':shop_id,'table':TABLE_NAME,
            'business_key':key,'code':code,'message':ERRORS[code],'status':'pending','created_at':time.time(),
            'sealed_evidence':raw.seal(evidence),'policy':POLICY},workspace)
    return identity


AUTO_FIELDS = tuple(RULES['commission_fields'])
FORWARD = RULES['forward']


def allowed_change(before, after):
    """Only known monotonic changes, matched by unchanged attribution identity."""
    import re
    left, right = copy.deepcopy(before), copy.deepcopy(after)
    old, new = left.pop('skus'), right.pop('skus')
    if len(old)!=len(new) or not old:return False
    stamp=right.get('delivery_time')
    if (left.get('delivery_time') in (None,0) and not isinstance(left.get('delivery_time'),bool)
            and type(stamp) is int and stamp>0 and stamp>=left['create_time']):
        left['delivery_time']=stamp
    if raw.encoded(left)!=raw.encoded(right):return False
    def identity(row):
        return raw.encoded({k:v for k,v in row.items() if k not in AUTO_FIELDS and k!='settlement_status'})
    previous={identity(v):v for v in old}
    if len(previous)!=len(old):return False
    for row in new:
        prior=previous.pop(identity(row),None)
        if prior is None:return False
        status=row.get('settlement_status')
        if (isinstance(status,str) and isinstance(prior.get('settlement_status'),str)
                and status in FORWARD.get(prior['settlement_status'],())):
            prior['settlement_status']=status
        for field in AUTO_FIELDS:
            value=row.get(field)
            if prior.get(field) not in (None,{}) or not isinstance(value,dict) or not value:continue
            price=row.get('price')
            if (not isinstance(price,dict) or set(value)!={'amount','currency'}
                or not isinstance(value['amount'],str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',value['amount'])
                or not isinstance(value['currency'],str) or not re.fullmatch('[A-Z]{3}',value['currency'])
                or value['currency']!=price.get('currency')):return False
            prior[field]=value
        if raw.encoded(prior)!=raw.encoded(row):return False
    return True


def apply_change(conn,old,value,read_id,refs,queried_at,*,confirmed_pair=None):
    before=raw.unseal(old['sealed'])
    if (queried_at<old['last_checked_at'] or before['skus']!=old['skus']
        or raw.digest(normalized(before))!=old['content_hash']
        or (confirmed_pair!=raw.digest([before,value]) and not allowed_change(before,value))):return None
    shop,oid,w=old['shop_id'],old['order_id'],old['workspace']
    key=raw.key_clause(orders,w,shop,order_id=oid)
    if value['id']!=oid:raise CaptureError('联盟订单身份不匹配')
    uid=raw.digest([w,shop,oid,old['content_hash'],read_id])
    history=dict(id=uid,shop_id=shop,order_id=oid,read_id=read_id,changed_at=time.time(),
                 username_confirmed=confirmed_pair is not None,update_rules=RULES['version'],sealed=raw.seal({'before':dict(old),'after':value}))
    store.put(conn,'affiliate_order_history',history,w)
    def unique(k):return sorted({v[k] for v in value['skus'] if isinstance(v.get(k),str) and v[k]})
    changes=dict(delivery_time=value.get('delivery_time'),skus=value['skus'],
                 creator_usernames=unique('creator_username'),settlement_statuses=unique('settlement_status'),
                 sealed=raw.seal(value),content_hash=raw.digest(normalized(value)),request_ids=refs,
                 observed_at=time.time(),last_checked_at=queried_at)
    result=conn.execute(update(orders).where(*key,orders.c.content_hash==old['content_hash'],
        orders.c.last_checked_at==old['last_checked_at']).values(**changes))
    saved=conn.execute(select(orders).where(*key)).mappings().one()
    if (result.rowcount!=1 or any(saved[k]!=v for k,v in changes.items())
        or raw.unseal(saved['sealed'])!=value or store.get(uid,'affiliate_order_history',w,conn)!=history):
        raise CaptureError('联盟变更回读不一致')
    return uid


def ingest(conn,workspace,shop_id,pages,lo,hi,*,queried_at=None):
    """Only complete native API windows may publish. Business changes remain decisions."""
    now=time.time();queried_at=queried_at or now
    identity=raw.digest([workspace,shop_id,lo,hi,raw.digest(pages)])
    # Exact response envelopes are encrypted before any validation or projection.
    if not store.get(identity,'affiliate_api_read',workspace,conn):
        store.put(conn,'affiliate_api_read',{'id':identity,'shop_id':shop_id,'from_time':lo,'to_time':hi,
            'queried_at':queried_at,'sealed_pages':raw.seal(pages),'origin':'live_official_api'},workspace)
    try:grouped,refs,count=assemble(pages,lo,hi)
    except (CaptureError,raw.LedgerError) as exc:
        did=decision(conn,workspace,shop_id,'AFFILIATE_PAGE_INVALID',{}, {'read_id':identity,'reason':str(exc)})
        return {'complete':False,'inserted':0,'unchanged':0,'decisions':[did],'read_id':identity}
    inserted=unchanged=updated=0;decisions=[]
    from app.field_catalog import register
    for oid,value in grouped.items():
        register(conn,workspace,TABLE_NAME,value)
        clause=raw.key_clause(orders,workspace,shop_id,order_id=oid)
        old=conn.execute(select(orders).where(*clause).with_for_update()).mappings().first()
        fingerprint=raw.digest(normalized(value))
        if old:
            if old['content_hash']!=fingerprint:
                if apply_change(conn,old,value,identity,refs,queried_at):
                    updated+=1
                    continue
                decisions.append(decision(conn,workspace,shop_id,'AFFILIATE_ORDER_CHANGED',{'order_id':oid},
                    {'before':raw.unseal(old['sealed']),'after':value,'read_id':identity}))
            else:
                conn.execute(update(orders).where(*clause).values(last_checked_at=max(old['last_checked_at'],queried_at)))
                unchanged+=1
            continue
        entries=value['skus']
        unique=lambda field:sorted({s[field] for s in entries if isinstance(s.get(field),str) and s[field]})
        conn.execute(orders.insert().values(workspace=workspace,shop_id=shop_id,order_id=oid,
            create_time=value['create_time'],delivery_time=value.get('delivery_time'),status=value.get('status'),
            skus=entries,sku_ids=unique('sku_id'),product_ids=unique('product_id'),
            creator_usernames=unique('creator_username'),settlement_statuses=unique('settlement_status'),
            attribution_count=len(entries),sealed=raw.seal(value),content_hash=fingerprint,request_ids=refs,
            observed_at=now,last_checked_at=queried_at));inserted+=1
    previous=conn.execute(select(orders.c.order_id).where(*raw.key_clause(orders,workspace,shop_id),
        orders.c.create_time>=lo,orders.c.create_time<hi)).scalars().all()
    for oid in set(previous)-set(grouped):
        decisions.append(decision(conn,workspace,shop_id,'AFFILIATE_ORDER_MISSING',{'order_id':oid},{'read_id':identity}))
    receipt={'id':raw.digest([workspace,shop_id,lo,hi]),'shop_id':shop_id,'from_time':lo,'to_time':hi,
        'complete':not decisions,'order_count':len(grouped),'attribution_count':count,'read_id':identity,
        'queried_at':queried_at,'inserted':inserted,'updated':updated,'unchanged':unchanged,'decisions':decisions,'policy':POLICY}
    # Verify every accepted row against the fetched business value before reporting success.
    for oid,value in grouped.items():
        if not any((store.get(d,'affiliate_order_decision',workspace,conn)['business_key'] or {}).get('order_id')==oid for d in decisions):
            saved=conn.execute(select(orders.c.sealed,orders.c.content_hash).where(*raw.key_clause(orders,workspace,shop_id,order_id=oid))).one()
            if raw.digest(normalized(raw.unseal(saved[0])))!=raw.digest(normalized(value)) or saved[1]!=raw.digest(normalized(value)):
                raise CaptureError('联盟订单写入回读校验失败')
    store.put(conn,'affiliate_order_window',receipt,workspace)
    return receipt


async def read_window(workspace,shop_id,lo,hi,*,call=None,heartbeat=lambda:None):
    from app.analytics_sources import request
    call=call or request;pages=[];token='';seen=set()
    for _ in range(1000):
        heartbeat()
        response=await call(workspace,shop_id,ENDPOINT,{'page_size':'100',**({'page_token':token} if token else {})},
            {'create_time_ge':lo,'create_time_lt':hi})
        pages.append({'response':response,'retrieved_at':time.time()})
        token=(response.get('data') or {}).get('next_page_token') or ''
        if not token or token in seen:return pages
        seen.add(token)
    return pages  # ingest explicitly rejects an unterminated page sequence.


def capture(workspace,shop_id,conn=None):
    return store.get(raw.digest([workspace,shop_id,'affiliate_history']),'affiliate_order_capture',workspace,conn) or {}


def active(workspace,shop_id,conn=None):
    gate=store.get(raw.digest([workspace,shop_id,'affiliate_cutover']),'affiliate_order_cutover',workspace,conn) or {}
    if gate.get('status')!='active':return False
    if gate.get('policy')!=POLICY:raise CaptureError('AFFILIATE_READER_POLICY_MISMATCH')
    return True


def readiness(workspace,shop_id,conn=None):
    if conn is None:
        with store.db() as opened:return readiness(workspace,shop_id,opened)
    from sqlalchemy import func
    state=capture(workspace,shop_id,conn);blockers=[]
    if state.get('status')!='completed' or state.get('policy')!=POLICY:
        blockers.append({'code':'AFFILIATE_HISTORY_NOT_COMPLETED','status':state.get('status')})
    pending=[json_value for payload, in conn.execute(select(store.records.c.payload).where(
        store.records.c.kind=='affiliate_order_decision',store.records.c.shop==workspace))
        if (json_value:=json.loads(payload)).get('shop_id')==shop_id and json_value.get('status')=='pending']
    if pending:blockers.append({'code':'AFFILIATE_DECISIONS_PENDING','count':len(pending)})
    from app.analytics_sources import job_units, identity
    for payload, in conn.execute(select(store.records.c.payload).where(store.records.c.kind=='analytics_job',store.records.c.shop==workspace)):
        job=json.loads(payload)
        if job.get('status') not in ('queued','running','history_queued'):continue
        completed=set(job.get('completed',[]))|{identity(v) for v in job.get('errors',[])}
        if any(u['shop_id']==shop_id and u['source']=='affiliate' and identity(u) not in completed for u in job_units(job)):
            blockers.append({'code':'LEGACY_AFFILIATE_JOB_PENDING'});break
    count=conn.execute(select(func.count()).select_from(orders).where(*raw.key_clause(orders,workspace,shop_id))).scalar_one()
    if not blockers:
        # Verify THIS successful history generation, not unrelated old interval receipts.
        receipts=[v for payload, in conn.execute(select(store.records.c.payload).where(
            store.records.c.kind=='affiliate_order_window',store.records.c.shop==workspace))
            if (v:=json.loads(payload)).get('shop_id')==shop_id and
            v.get('queried_at',0)>=state['started_at']]
        # A later dashboard query can overlap the historical scan. It supplies
        # fresh values, never evidence that a missing historical range was read.
        end=state.get('finished_at',float('inf'))
        baseline=sorted((r for r in receipts if r['queried_at']<=end and
            r['from_time']>=state['from_time'] and r['to_time']<=state['to_time']),key=lambda r:r['from_time'])
        later=sorted((r for r in receipts if r['queried_at']>end),key=lambda r:r['queried_at'])
        cursor=state['from_time'];expected={}
        for receipt in baseline+later:
            if (receipt['queried_at']<=end and receipt['from_time']!=cursor) or not receipt['complete']:
                blockers.append({'code':'AFFILIATE_HISTORY_GAP'});break
            evidence=store.get(receipt['read_id'],'affiliate_api_read',workspace,conn)
            if (not evidence or evidence.get('shop_id')!=shop_id or evidence.get('origin')!='live_official_api'
                or any(evidence.get(k)!=receipt[k] for k in ('from_time','to_time'))):
                blockers.append({'code':'AFFILIATE_EVIDENCE_MISSING'});break
            try:grouped,_,_=assemble(raw.unseal(evidence['sealed_pages']),receipt['from_time'],receipt['to_time'])
            except (CaptureError,raw.LedgerError):
                blockers.append({'code':'AFFILIATE_EVIDENCE_INVALID'});break
            expected.update({oid:raw.digest(normalized(v)) for oid,v in grouped.items()})
            if receipt['queried_at']<=end:cursor=receipt['to_time']
        if cursor!=state['to_time'] or not state.get('earliest_request_id'):
            blockers.append({'code':'AFFILIATE_HISTORY_GAP'})
        actual={}
        for row in conn.execute(select(orders).where(*raw.key_clause(orders,workspace,shop_id))).mappings():
            try:
                value=raw.unseal(row['sealed']);fingerprint=raw.digest(normalized(value))
                actual[row['order_id']]=fingerprint
                if fingerprint!=row['content_hash'] or value['skus']!=row['skus']:
                    blockers.append({'code':'AFFILIATE_STORED_CONTENT_MISMATCH'});break
            except (ValueError,KeyError):
                blockers.append({'code':'AFFILIATE_STORED_CONTENT_INVALID'});break
        if expected!=actual:blockers.append({'code':'AFFILIATE_SOURCE_HASH_MISMATCH'})
    return {'shop_id':shop_id,'rows':count,'ready':not blockers,'blockers':blockers,'policy':POLICY}


def _activate_verified(conn,workspace,shop_id,report):
    store.put(conn,'affiliate_order_cutover',{'id':raw.digest([workspace,shop_id,'affiliate_cutover']),
        'shop_id':shop_id,'status':'active','policy':POLICY,'verified_at':time.time(),'row_count':report['rows']},workspace)
    if not active(workspace,shop_id,conn):raise CaptureError('AFFILIATE_CUTOVER_READBACK_FAILED')
    return report


def activate(workspace,shop_id):
    # Individual cutovers are forbidden once a workspace migration is requested.
    if store.list_records('dashboard_source_migration',workspace):raise CaptureError('GROUP_MIGRATION_REQUIRED')
    with store.db(write=True) as conn:
        report=readiness(workspace,shop_id,conn)
        if not report['ready']:raise CaptureError('AFFILIATE_CUTOVER_BLOCKED')
        proof=store.get(raw.digest([workspace,shop_id,'dashboard_api']),'dashboard_consumer',workspace,conn) or {}
        if proof.get('affiliate_policy')!=POLICY:raise CaptureError('AFFILIATE_API_NOT_LOADED')
        return _activate_verified(conn,workspace,shop_id,report)


def snapshot(workspace,shop_id,window,zone):
    if not active(workspace,shop_id):return None
    from app.analytics_sources import bounds
    limits=bounds(window,zone);state=capture(workspace,shop_id)
    with store.db() as conn:
        rows=conn.execute(select(orders.c.sealed).where(*raw.key_clause(orders,workspace,shop_id),
            orders.c.create_time>=limits['create_time_ge'],orders.c.create_time<limits['create_time_lt'])).scalars().all()
        pending=any((r:=json.loads(p)).get('shop_id')==shop_id and r.get('status')=='pending'
            for p, in conn.execute(select(store.records.c.payload).where(store.records.c.kind=='affiliate_order_decision',store.records.c.shop==workspace)))
    return {'shop_id':shop_id,'source':'affiliate','storage':TABLE_NAME,'read_model':True,
        'data':{'rows':[raw.unseal(row) for row in rows]},'complete':state.get('status')=='completed' and not pending,
        'retrieved_at':state.get('finished_at') or state.get('started_at') or 0,
        'observed_until':state.get('to_time'),'freshness_seconds':26*3600,
        'update_schedule':'每天北京时间06:00全历史回查','date_basis':'order_created_date_local_v2',
        'evidence':[{'policy':POLICY,'origin':'live_official_api','capture_id':state.get('id')}],
        'start_date':str(window.start_date),'end_date':str(window.end_date)}
