"""Non-order adapters. Each confirmation binds both the local and remote snapshot."""
import time
from collections import defaultdict
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import select, update
from app import store, order_ledger as raw, affiliate_orders as affiliate, native_finance_sync as finance
from app.database_change_plan import group_changes

AFF='affiliate_order_decision'
FIN='financial_decision'
TITLES={AFF:'联盟达人订单',FIN:'财务记录','order_capture':'订单'}
TABLES={'affiliate':affiliate.orders,'sku':finance.f.summaries,'transaction':finance.ledger.records}


def locate(c,w,s,oid,domain,tid=None):
    table=TABLES[domain]
    key={'id':tid} if domain=='transaction' else {'order_id':oid}
    rows=c.execute(select(table).where(*raw.key_clause(table,w,s,**key)).with_for_update()).mappings()
    if domain=='sku':
        return {r['sku_id']:{k:v for k,v in r.items() if k not in ('workspace','shop_id','order_id','sku_id','calculated_at','source_hash')} for r in rows}
    return dict(rows.one())


def identity_ok(before,after):
    def fixed(v):
        body={k:x for k,x in v.items() if k not in ('skus','delivery_time')}
        ids=[]
        for sku in v['skus']:
            ids.append(raw.digest({k:x for k,x in sku.items() if k not in
                       (*affiliate.AUTO_FIELDS,'creator_username','settlement_status')}))
        return raw.digest([body,sorted(ids)]) if len(set(ids))==len(ids) else None
    if not fixed(before) or fixed(before)!=fixed(after):return False
    if before.get('delivery_time')!=after.get('delivery_time') and (
            type(after.get('delivery_time'))!=int or after['delivery_time']<after['create_time']):return False
    for sku in after['skus']:
        for name in ('creator_username','settlement_status'):
            if name in sku and (not isinstance(sku[name],str) or not sku[name].strip()):return False
        for field in affiliate.AUTO_FIELDS:
            price=sku.get(field)
            if price:
                if not isinstance(price,dict) or price.get('currency')!=(sku.get('price') or {}).get('currency'):return False
                finance.f.amount(price.get('amount'))
    return True


async def fetch(w,s,oid,kind,event):
    bk=event['business_key']
    if kind==AFF:
        if event.get('code')!='AFFILIATE_ORDER_CHANGED':raise ValueError('联盟分页不完整，请先重试联盟同步。')
        with store.db() as c:lo=raw.unseal(locate(c,w,s,oid,'affiliate')['sealed'])['create_time']
        stamp=time.time()
        pages=await affiliate.read_window(w,s,lo,lo+1)
        data,refs,_=affiliate.assemble(pages,lo,lo+1)
        if oid not in data:raise ValueError('平台未返回该联盟订单，请检查归因和查询时间。')
        return 'affiliate',data[oid],(lo,pages,refs,stamp)
    if event.get('code')=='RAW_CONTENT_CHANGED':
        tid=raw.identifier(bk.get('transaction_id'),'流水ID')
        sid=raw.identifier(bk.get('statement_id'),'结算单ID')
        matches=[(ctx,t) for ctx,t in await finance.flows(w,s,sid) if t['id']==tid]
        if len(matches)!=1:raise ValueError('结算单没有唯一匹配的流水，请核查流水归属。')
        ctx,tx=matches[0]
        stamp=ctx.get('create_time')
        if type(stamp)!=int:raise ValueError('缺少结算时间，无法复核付款信息。')
        reply=await finance.transport.call(w,s,'/finance/202309/statements',dict(statement_time_ge=stamp,
            statement_time_lt=stamp+1,page_size='100',sort_field='statement_time',sort_order='ASC'))
        data=reply['data']
        bills=[b for b in data.get('statements',[]) if b['id']==sid and b.get('statement_time')==stamp]
        if data.get('next_page_token') or len(bills)!=1:raise ValueError('付款信息无法唯一核对，请重查结算单。')
        values=finance.ledger.prepare(w,s,sid,tx,ctx,bills[0])
        return 'transaction',raw.unseal(values['sealed']),values
    if bk.get('transaction_id') or not event.get('sealed_evidence'):
        raise ValueError('缺少可核对的原始流水，需先补齐财务证据。')
    evidence=raw.unseal(event['sealed_evidence'])
    if not isinstance(evidence,dict) or not isinstance(evidence.get('after'),dict) or 'sku_transactions' not in evidence['after']:
        raise ValueError('该财务异常不能通过更新 SKU 处理，请核对原始结算流水。')
    reply=await finance.transport.call(w,s,f'/finance/202501/orders/{oid}/statement_transactions',{})
    return 'sku',reply['data'],reply.get('request_id')


def checked(c,w,s,oid,domain,live,old):
    if domain=='affiliate':
        before=raw.unseal(old['sealed'])
        if not identity_ok(before,live):raise ValueError('联盟商品、数量或归因身份不一致，请核对明细。')
        return before,live
    if domain=='transaction':
        before=raw.unseal(old['sealed'])
        if not (live['record'].get('type') and live['record'].get('settlement_amount') is not None):
            raise ValueError('流水缺少交易类型或净结算金额，不能覆盖。')
        keys=('type','id','order_id','adjustment_id','adjustment_order_id','associated_order_id','order_create_time')
        if (old['statement_id']!=live['context']['id'] or not old['currency'] or
            old['currency']!=(live['record'].get('currency') or live['context'].get('currency')) or
            any(before['record'].get(k)!=live['record'].get(k) for k in keys) or
            oid not in [live['record'].get(k) for k in ('order_id','adjustment_order_id','associated_order_id')]):
            raise ValueError('流水归属或币种变化，需先核查新旧结算单。')
        for k in ('settlement_amount','shipping_cost_amount','fee_tax_amount','revenue_amount'):
            if k in live['record']:finance.f.amount(live['record'][k])
        return before,live
    proposed=finance.projections(live,oid)
    if not old or old.keys()!=proposed.keys() or any(old[k][f]!=v[f] for k,v in proposed.items()
            for f in ('currency','quantity','order_create_time')):
        raise ValueError('SKU、数量、创建时间或币种不匹配，请核对原始流水。')
    table=finance.ledger.records
    rows=c.execute(select(table).where(*raw.key_clause(table,w,s,order_id=oid),table.c.type=='ORDER')).mappings().all()
    for field in ('settlement_amount','shipping_cost_amount','fee_tax_amount','revenue_amount'):
        actual=defaultdict(Decimal);expected=defaultdict(Decimal)
        for tx in rows:
            if tx['currency']!=live['currency']:raise ValueError('流水币种不一致。')
            actual[tx['statement_id']]+=finance.f.amount(tx[field])
        for part in live['sku_transactions']:expected[part['statement_id']]+=finance.f.amount(part[field])
        if not actual or set(actual)!=set(expected) or actual!=expected:raise ValueError('结算流水与 SKU 金额不符，请先核对收入、运费、税费和净额。')
    return old,proposed


def process(c,w,state,event,response,action):
    from app.database_notifications import financial_comparison
    domain,live,extra=response
    s,oid=state['shop_id'],state['order_id']
    tid=event['business_key'].get('transaction_id')
    old=locate(c,w,s,oid,domain,tid)
    before,after=checked(c,w,s,oid,domain,live,old)
    effect=dict(domain=domain,tid=tid,before=before,after=after,live_hash=raw.digest(live))
    if action=='recheck':
        changes=financial_comparison(dict(table=TABLES[domain].name,sealed_evidence=raw.seal(dict(before=before,after=after))))
        if not changes:raise ValueError('当前数据与平台一致，请复核原同步事件，无需覆盖数据。')
        state.update(status='ready',can_apply=True,checked_at=time.time(),plan_id=str(uuid4()),rule_options=[],
            policy_scope_protocol='common-evidence-v1',sealed_domain=raw.seal(effect),changes=changes,
            grouped_changes=group_changes(changes),checks={},writes_committed=False,verified=False,
            recommendation='核对差异后，确认仅更新这笔记录。',impact=TABLES[domain].name+' · 仅本笔，保留历史，不新增规则。',
            message='已核对最新平台数据，等待你确认。')
        return
    if raw.digest(effect)!=raw.digest(raw.unseal(state['sealed_domain'])) or time.time()-state['checked_at']>600:
        raise ValueError('数据已变化或方案已过期，请重新查询再确认。')
    from app.conflict_assistant import freeze
    freeze(state,effect,[])
    if domain=='affiliate':
        lo,pages,refs,stamp=extra
        rid=raw.digest([w,s,lo,lo+1,raw.digest(pages)])
        store.put(c,'affiliate_api_read',dict(id=rid,shop_id=s,from_time=lo,to_time=lo+1,queried_at=stamp,
            sealed_pages=raw.seal(pages),origin='live_official_api'),w)
        if not affiliate.apply_change(c,old,live,rid,refs,stamp,confirmed_pair=raw.digest([before,after])):
            raise ValueError('联盟订单已变化，请重新查询。')
    elif domain=='transaction':
        table=TABLES[domain]
        result=c.execute(update(table).where(*raw.key_clause(table,w,s,id=tid),table.c.content_hash==old['content_hash']).values(**extra))
        if result.rowcount!=1:raise ValueError('流水已变化，请重新查询。')
    else:
        table=TABLES[domain]
        for sku,v in after.items():
            result=c.execute(update(table).where(*raw.key_clause(table,w,s,order_id=oid,sku_id=sku)).values(
                **v,source_hash=raw.digest(live),calculated_at=time.time()))
            if result.rowcount!=1:raise ValueError('SKU 已变化，请重新查询。')
        state['request_id']=extra
    store.put(c,'database_confirmed_change',dict(id=state['plan_id'],shop_id=s,order_id=oid,
        at=time.time(),sealed=raw.seal(dict(effect=effect,api=live))),w)
    finance.model.mark_dirty(c,w,s,oid)
    state.update(status='verifying',verified=False,verification_blocked=False,writes_committed=True,
        committed_at=time.time(),sealed_effect=raw.seal(effect),can_apply=False,message='已提交，正在核验。')


def matches(c,w,state,effect):
    domain=effect['domain']
    saved=locate(c,w,state['shop_id'],state['order_id'],domain,effect['tid'])
    history=store.get(state['plan_id'],'database_confirmed_change',w,c)
    if not history or raw.unseal(history['sealed'])['effect']!=effect:return False
    if domain=='sku':return saved==effect['after']
    if raw.unseal(saved['sealed'])!=effect['after']:return False
    if domain=='affiliate':
        after=effect['after']
        def projected(k):return sorted({r[k] for r in after['skus'] if isinstance(r.get(k),str) and r[k]})
        return (saved['skus']==after['skus'] and saved['content_hash']==raw.digest(affiliate.normalized(after))
                and saved['creator_usernames']==projected('creator_username')
                and saved['settlement_statuses']==projected('settlement_status')
                and saved['delivery_time']==after.get('delivery_time'))
    doc=effect['after']
    values=finance.ledger.prepare(w,state['shop_id'],doc['context']['id'],doc['record'],doc['context'],doc['statement_payment'])
    return all(saved[k]==v for k,v in values.items() if k not in ('sealed','observed_at'))
