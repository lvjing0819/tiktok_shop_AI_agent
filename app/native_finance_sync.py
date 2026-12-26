"""Live statement inventory, native transactions and independently verified SKU projections."""
import asyncio
import time
from collections import defaultdict, Counter
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import select, update
from app import store, order_ledger as raw, raw_financial_records as ledger
from app import finance_capture as f, finance_capture_sync as transport
from app import order_financial_summary as model, sku_statement_reconciliation as link
from app.analytics_sources import key

POLICY='native-finance-v1'


async def inventory(w,s,cutoff):
    result={}
    for lo in range(transport.FLOOR,cutoff,transport.WINDOW):
        hi=min(lo+transport.WINDOW,cutoff)
        checkpoint={}
        while True:
            token=checkpoint.get('page_token')
            data=(await transport.call(w,s,'/finance/202309/statements',{
                'statement_time_ge':lo,'statement_time_lt':hi,'sort_field':'statement_time',
                'sort_order':'ASC','page_size':'100',**({'page_token':token} if token else {})}))['data']
            if 'statements' not in data and not data.get('next_page_token') and not data.get('total_count'):
                data={**data,'statements':[]}
            rows,checkpoint=transport.page(data,'statements',checkpoint)
            for v in rows:
                if v['id'] in result or not lo<=v['statement_time']<hi:
                    raise raw.LedgerError('结算单重复或超出查询边界')
                result[v['id']]=v
            if not checkpoint['page_token']:break
    return result


async def flows(w,s,sid):
    checkpoint={};entries=[]
    while True:
        token=checkpoint.get('page_token')
        reply=await transport.call(w,s,f'/finance/202501/statements/{sid}/statement_transactions',{
            'page_size':'100','sort_field':'order_create_time','sort_order':'ASC',
            **({'page_token':token} if token else {})})
        d=reply['data']
        if d.get('id')!=sid or type(d.get('total_count')) is not int:
            raise raw.LedgerError('流水结算单或总数缺失')
        rows,checkpoint=transport.page(d,'transactions',checkpoint)
        context={k:v for k,v in d.items() if k not in ('transactions','next_page_token')}
        entries.extend((context,r) for r in rows)
        if not checkpoint['page_token']:return entries


def projections(data,oid):
    rows=link.complete_order(data,oid)
    groups=defaultdict(list)
    for row in rows:groups[row['sku_id']].append(row)
    for field,sku in [('revenue_amount','revenue_amount'),('fee_and_tax_amount','fee_tax_amount'),
                      ('shipping_cost_amount','shipping_cost_amount'),('settlement_amount','settlement_amount')]:
        if f.amount(data.get(field))!=sum(f.amount(r.get(sku)) for r in rows):
            raise f.ReviewRequired('ORDER_SKU_TOTAL_MISMATCH')
    return {k:f.summarize_group(v,data.get('currency'),data.get('order_create_time')) for k,v in groups.items()}


def save_order(c,w,s,oid,data):
    if f.no_statement_data(data):
        f.read_receipt(c,w,s,oid,data)
        return 'deferred'
    clause=raw.key_clause(f.summaries,w,s,order_id=oid)
    existing={r['sku_id']:dict(r) for r in c.execute(select(f.summaries).where(*clause).with_for_update()).mappings()}
    try:
        proposed=projections(data,oid)
        current=defaultdict(Decimal);expected=defaultdict(Decimal)
        for tx in c.execute(select(ledger.records).where(*raw.key_clause(ledger.records,w,s,order_id=oid),
                                                       ledger.records.c.type=='ORDER')).mappings():
            if tx['currency']!=data['currency']:raise f.ReviewRequired('SKU_CURRENCY_MISMATCH')
            current[tx['statement_id']]+=f.amount(tx['settlement_amount'])
        for row in data['sku_transactions']:expected[row['statement_id']]+=f.amount(row['settlement_amount'])
        if current!=expected:raise f.ReviewRequired('SKU_NATIVE_STATEMENT_MISMATCH')
        additions={}
        if existing:
            if existing.keys()!=proposed.keys():raise f.ReviewRequired('SKU_PROJECTION_CHANGED')
            allowed={'adjustment_amount','adjustment_type','adjustment_statement_id','adjustment_details','net_settlement_amount','status'}
            for sku,v in proposed.items():
                before=existing[sku]
                changed={k for k,val in v.items() if before[k]!=val}
                if not changed:continue
                prior=before['adjustment_details'] or []
                after=v['adjustment_details']
                if (changed-allowed or len(after)<=len(prior) or any(item not in after for item in prior)
                        or before['status'] not in ('ready','review')
                        or f.amount(before['net_settlement_amount'])!=f.amount(before['base_settlement_amount'])+sum(f.amount(item['amount']) for item in prior)):
                    raise f.ReviewRequired('SKU_PROJECTION_CHANGED')
                # A supplement must reconcile at the individual statement level.
                for field in ('revenue_amount','fee_tax_amount','shipping_cost_amount','settlement_amount'):
                    actual=defaultdict(Decimal);expected=defaultdict(Decimal)
                    for tx in c.execute(select(ledger.records).where(*raw.key_clause(ledger.records,w,s,order_id=oid),
                                                                    ledger.records.c.type=='ORDER')).mappings():
                        actual[tx['statement_id']]+=f.amount(tx[field])
                    for part in data['sku_transactions']:expected[part['statement_id']]+=f.amount(part[field])
                    if actual!=expected:raise f.ReviewRequired('SKU_NATIVE_STATEMENT_MISMATCH')
                additions[sku]={k:v[k] for k in allowed}
    except raw.LedgerError as exc:
        f.decision(c,w,s,getattr(exc,'code','SKU_EVIDENCE_INVALID'),{'order_id':oid},
                   {'before':existing,'after':data,'message':str(exc)})
        return 'review'
    for sku,values in additions.items():
        before=existing[sku]
        uid=raw.digest([w,s,oid,sku,before['source_hash'],data])
        store.put(c,'sku_adjustment_history',dict(id=uid,shop_id=s,order_id=oid,sku_id=sku,
            updated_at=time.time(),sealed=raw.seal(dict(before=before,after=values,evidence=data))),w)
        result=c.execute(update(f.summaries).where(*clause,f.summaries.c.sku_id==sku,
            f.summaries.c.source_hash==before['source_hash']).values(**values,source_hash=raw.digest(data),calculated_at=time.time()))
        if result.rowcount!=1:raise raw.LedgerError('SKU更新期间原记录发生变化')
    if not existing:
        for sku,v in proposed.items():
            c.execute(f.summaries.insert().values(workspace=w,shop_id=s,order_id=oid,sku_id=sku,
                **v,source_hash=raw.digest(data),calculated_at=time.time()))
    if additions or not existing:
        saved={r['sku_id']:r for r in c.execute(select(f.summaries).where(*clause)).mappings()}
        if saved.keys()!=proposed.keys() or any(any(saved[k][a]!=b for a,b in v.items()) for k,v in proposed.items()):
            raise raw.LedgerError('SKU汇总回读失败')
    return 'completed'


def write_bill(c,w,s,bill,entries,removed,state):
    counts=Counter()
    for context,tx in entries:
        result=ledger.sync_transaction(c,w,s,bill,context,tx,removed)
        counts[result]+=1
        links={raw.identifier(tx[k],'关联订单') for k in ('order_id','adjustment_order_id','associated_order_id') if tx.get(k)}
        if len(links)>1 or tx['type'] not in f.KNOWN_TYPES:
            f.decision(c,w,s,'AMBIGUOUS_ORDER_LINK' if len(links)>1 else 'UNRECOGNISED_TRANSACTION_TYPE',
                       {'transaction_id':tx['id'],'statement_id':bill['id']},tx)
        for oid in links:
            if result!='unchanged':
                model.mark_dirty(c,w,s,oid)
                enqueue(c,w,s,oid,state)
    return counts


def enqueue(c,w,s,oid,state):
    jid=key(state['run_id'],'order',oid)
    if not store.get(jid,'finance_order_job',w,c):
        store.put(c,'finance_order_job',dict(id=jid,run_id=state['run_id'],order_id=oid,shop_id=s,status='queued'),w)


async def order_job(w,job):
    s=job['shop_id'];oid=job['order_id']
    try:
        reply=await transport.call(w,s,f'/finance/202501/orders/{oid}/statement_transactions',{})
        with store.db(write=True) as c:
            status=save_order(c,w,s,oid,reply['data'])
            store.put(c,'finance_order_job',{**job,'status':status,'error_info':None,
                       'request_id':reply.get('request_id')},w)
            model.remember_query(c,w,s,oid,status,time.time(),origin='order_api',
                                 request_id=reply.get('request_id'),run_id=job['run_id'])
            model.mark_dirty(c,w,s,oid)
        job['status']=status
    except Exception as exc:
        job.update(status='retry',error_info=transport.error_info(exc))
        with store.db(write=True) as c:
            store.put(c,'finance_order_job',job,w)
            model.remember_query(c,w,s,oid,'retry',time.time(),origin='order_api',
                                 error_info=job['error_info'],run_id=job['run_id'])
            model.mark_dirty(c,w,s,oid)


def finish_run(c,w,state,pending):
    # Publish the terminal state and its refresh requests atomically. A summary
    # built mid-run must be checked again even if the source amounts didn't change.
    s=state['shop_id']
    latest=store.get(state['id'],'finance_capture',w,c)
    if not latest or latest['run_id']!=state['run_id']:
        raise raw.LedgerError('财务批次已变化')
    final=dict(state,phase='done',finished_at=time.time(),
               status='completed_with_reviews' if pending else 'completed',decision_count=len(pending))
    store.put(c,'finance_capture',final,w)
    t=model.summaries
    ids=c.execute(select(t.c.order_id).where(*raw.key_clause(t,w,s),
                  t.c.finance_status.in_(['observed_partial','query_failed']))).scalars().all()
    for oid in ids:model.mark_dirty(c,w,s,oid)
    return final


async def sync_shop(workspace,shop_id,*,progress=lambda state:None,concurrency=4,refresh=False,raw_only=False):
    w,s=workspace,shop_id
    if raw_only:raise raw.LedgerError('常规同步须同时核对原始流水和SKU')
    identity=key('finance_capture_v1',w,s)
    state=store.get(identity,'finance_capture',w)
    if state and (state.get('discovery_policy')!=POLICY or refresh and state['status'] in ('completed','completed_with_reviews')):
        store.save({**state,'id':state['run_id'],'archived_at':time.time()},'finance_capture_history',w)
        state=None
    if state and state['status'] in ('completed','completed_with_reviews'):return state
    if not state:
        state=dict(id=identity,shop_id=s,run_id=str(uuid4()),discovery_policy=POLICY,phase='discover',
                   started_at=time.time(),to_time=int(time.time()),raw_only=False,counts={},processed_bills=[])
    def save(**values):
        state.update(values)
        store.save(state,'finance_capture',w)
        progress(state)
    model.acknowledge(w,s,'finance')
    save(status='running',error=None,error_info=None,error_detail=None)
    try:
        if state['phase']!='orders':
            with store.db() as c:
                local=defaultdict(set)
                for sid,tid in c.execute(select(ledger.records.c.statement_id,ledger.records.c.id).where(
                        *raw.key_clause(ledger.records,w,s))):
                    local[sid].add(tid)
            bills=await inventory(w,s,state['to_time'])
            if not bills and local:raise raw.LedgerError('平台结算单目录为空，保留原值')
            save(phase='flows',statements_seen=len(bills))
            removed={}
            for sid in local.keys()-bills.keys():
                prior=await flows(w,s,sid)
                removed[sid]={'checked_at':time.time(),'ids':[v['id'] for _,v in prior]}
            seen=set()
            for sid,bill in sorted(bills.items(),key=lambda pair:pair[1]['statement_time']):
                if sid in state['processed_bills']:continue
                if sid in local and bill['statement_time']<state['to_time']-2*86400:continue
                entries=await flows(w,s,sid)
                ids={tx['id'] for _,tx in entries}
                if seen & ids or local.get(sid,set())-ids:
                    raise raw.LedgerError('跨结算单重复流水或历史流水缺失，保留原值')
                seen.update(ids)
                with store.db(write=True) as c:
                    counts=write_bill(c,w,s,bill,entries,removed,state)
                    updated={**state,'counts':dict(Counter(state['counts'])+counts),
                             'processed_bills':state['processed_bills']+[sid]}
                    store.put(c,'finance_capture',updated,w)
                state.update(updated);progress(state)
            with store.db(write=True) as c:
                for sid in removed:
                    remaining=c.execute(select(ledger.records.c.id).where(*raw.key_clause(ledger.records,w,s,statement_id=sid))).scalars().all()
                    if remaining:
                        f.decision(c,w,s,'UNRESOLVED_STATEMENT_REFERENCE',{'statement_id':sid},{'remaining':sorted(remaining)})
                # Also repair earlier omissions, even when a bill did not change on this run.
                sku_ids=set(c.execute(select(f.summaries.c.order_id).where(*raw.key_clause(f.summaries,w,s))).scalars())
                # Adjustment-only orders may have no order_id on the transaction.
                # Recheck these on every run so deferred evidence belongs to this run.
                t=ledger.records
                order_ids=set()
                for fields in c.execute(select(t.c.order_id,t.c.adjustment_order_id,t.c.associated_order_id)
                                        .where(*raw.key_clause(t,w,s))):
                    links={v for v in fields if v}
                    if len(links)==1:order_ids.update(links)
                for oid in order_ids-sku_ids:
                    if oid:enqueue(c,w,s,oid,state)
            save(phase='orders',orders_discovered=True,order_count=len(transport.jobs(w,'finance_order_job',state['run_id'])))
        if not await transport.run_jobs(w,state,'finance_order_job',order_job,progress,concurrency):
            failures=[j for j in transport.jobs(w,'finance_order_job',state['run_id']) if j['status']=='retry']
            save(status='retry',error_info=failures[0].get('error_info') if failures else None)
            return state
        pending=[d for d in store.list_records('financial_decision',w) if d['shop_id']==s and d['status'] in ('pending','approved_pending_recheck')]
        with store.db(write=True) as c:
            final=finish_run(c,w,state,pending)
        state.update(final)
        progress(state)
    except Exception as exc:
        save(status='retry',error=type(exc).__name__,error_info=transport.error_info(exc),
             error_detail=str(exc) if isinstance(exc,raw.LedgerError) else None)
    return state
