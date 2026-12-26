"""Process the audited Dec 18 cohort using fresh, encrypted live evidence."""
from reconcile_sku_statements import *
from functools import lru_cache

W='default'
OUT=ROOT/'work/sku-statement-reconcile/20261220-v2'
PROOF=OUT/'proof'
PREV=OUT.parent/'20261218-apply/receipt.json'
BACKUP=ROOT/'work/retire-financial-raw/20261215-162431/financial-raw-backup.sqlite'

def read(path):
    return raw.unseal(json.loads(path.read_text())['sealed'])

def load():
    groups=defaultdict(list)
    for item in json.loads(PREV.read_text())['results']:
        groups[item['shop_id'],item['order_id']].append(item)
    history=readonly(BACKUP)
    headers={};orders={};flows=defaultdict(list)
    for row in history.execute('select * from platform_financial_records_v1 where workspace=?',(W,)):
        shop=row['shop_id'];i=row['source_id']
        if row['source']=='order_financial' and (shop,i) not in groups:continue
        doc=raw.unseal(row['sealed'])['record']
        if row['source']=='statement':headers[shop,i]=doc
        elif row['source']=='order_financial':orders[shop,i]=doc
        elif row['source']=='statement_transaction':flows[shop,row['statement_id']].append(doc)
    history.close()
    return groups,headers,orders,flows

@lru_cache(64)
def pages(shop,sid,mtime):
    return read(PROOF/(shop+'s'+sid))

def check(shop,oid,items,headers,orders,flows,conn,*,allow_zero=False,allow_supplement=False,zero_net=False):
    current,stamp=read(PROOF/(shop+'.headers'))
    for t in items:
        a,b=t['old'],t['new']
        rule.check_header(headers.get((shop,a)),current.get(b),a,b,zero_net=zero_net)
    reply=read(PROOF/(shop+'o'+oid))
    if reply['response'].get('code')!=0 or not reply['response'].get('request_id'):
        raise rule.RecheckRequired('INVALID_ORDER_RESPONSE')
    old=orders[shop,oid];new=reply['response']['data']
    mapping=rule.reference_mapping(old,new,oid,allow_zero=allow_zero,allow_supplement=allow_supplement)
    if any(mapping.get(t['old'])!=t['new'] for t in items):
        raise rule.RecheckRequired('CANDIDATE_MAPPING_CHANGED')
    changed={a:b for a,b in mapping.items() if a!=b}
    data={}
    for a,b in changed.items():
        for sid in (a,b):
            path=PROOF/(shop+'s'+sid)
            data[sid]=pages(shop,sid,path.stat().st_mtime_ns)
        rows,_=rule.complete_statement(data[b],b)
        local=conn.execute(select(finance.records.c.sealed).where(finance.records.c.workspace==W,
            finance.records.c.shop_id==shop,finance.records.c.statement_id==b)).scalars()
        stored=rule.order_flows([raw.unseal(x)['record'] for x in local],oid)
        rows=rule.order_flows(rows,oid)
        if allow_zero:
            by_id={r['id']:r for r in stored}
            rows=[rule.comparable(r,by_id.get(r['id'])) for r in rows]
        if sorted(map(raw.digest,stored))!=sorted(map(raw.digest,rows)):
            raise rule.RecheckRequired('RAW_LEDGER_DIFFERS_FROM_PLATFORM')
    evidence=dict(before_order=old,after_order=new,old_statements={a:headers[shop,a] for a in changed},
        new_statements={b:current.get(b) for b in changed.values()},flow_pages=data,
        historical_flows={a:flows[shop,a] for a in changed},fetched_at=reply['fetched_at'],header_fetched_at=stamp)
    plans=[]
    for t in items:
        clause=raw.key_clause(finance.summaries,W,shop,order_id=oid,sku_id=t['sku_id'])
        row=dict(conn.execute(select(finance.summaries).where(*clause)).mappings().one())
        if row['base_statement_id']!=t['old']:raise rule.RecheckRequired('CURRENT_REFERENCE_CHANGED')
        p=rule.plan(row,old,new,evidence['old_statements'],evidence['new_statements'],data,
            fetched_at=reply['fetched_at'],header_fetched_at=stamp,historical_flows=evidence['historical_flows'],allow_zero=allow_zero,allow_supplement=allow_supplement,zero_net=zero_net)
        if not p or p['references']['base_statement_id']!=t['new']:raise rule.RecheckRequired('MAPPING_CHANGED')
        plans.append(p)
    return plans,evidence

def finish(engine,groups,result,baseline,policy=rule.FLOW_POLICY,run_suffix="-run"):
    verified={v.name:json.loads(v.read_text()) for v in (OUT/'verified').glob('*') if v.is_file()}
    if len(verified)+len(result)!=len(groups):raise RuntimeError('INCOMPLETE_COHORT')
    db=readonly(Path(store.database_url()[10:]).absolute())
    after={t:fingerprint(db,t) for t in baseline}
    db.close()
    if baseline[finance.records.name]!=after[finance.records.name]:raise RuntimeError('RAW_TABLE_CHANGED')
    report={'id':policy['id']+run_suffix,'policy':policy['id'],'orders':len(groups),'updated_orders':len(verified),
        'updated_skus':sum(len(v['history']) for v in verified.values()),'pending_orders':len(result),
        'before':baseline,'after':after,'finished_at':time.time(),
        'implementation_hash':hashlib.sha256(Path(rule.__file__).read_bytes()).hexdigest(),
        'reasons':dict(Counter(v['reason'] for v in result.values()))}
    with transaction(engine) as conn:
        for shop in sorted({s for s,_ in groups}):
            pending={k:v for k,v in result.items() if v['shop']==shop}
            if not pending and policy not in (rule.SUPPLEMENT_POLICY,rule.ZERO_NET_POLICY):continue
            notices=[json.loads(x) for x in conn.execute(select(store.records.c.payload).where(
                store.records.c.shop==W,store.records.c.kind=='financial_decision')).scalars()]
            matching=[x for x in notices if x.get('policy')==rule.POLICY and x.get('shop_id')==shop and x.get('status')=='pending']
            if len(matching)!=1:raise RuntimeError('UNEXPECTED_NOTICE_STATE')
            notice=matching[0]
            notice.update(message=f'{len(pending)} 笔订单未更新。请核对费用明细、流水匹配及付款状态。',
                latest_review_policy=policy['id'],latest_review_at=report['finished_at'],
                latest_review_sealed=raw.seal(pending),reason_counts=dict(Counter(v['reason'] for v in pending.values())),
                business_key={'order_count':len(pending),'statement_group_count':len({r['old'] for k in pending for r in groups[shop,k]})})
            if not pending:
                notice.update(status='resolved',resolved_at=report['finished_at'],
                    message='本店本批结算单关联已更新并回读核验。')
            store.put(conn,'financial_decision',notice,W)
        store.put(conn,'sku_statement_run',report,W)
    with engine.connect() as conn:
        assert store.get(report['id'],'sku_statement_run',W,conn)==report
        assert store.get(policy['id'],rule.POLICY_KIND,W,conn)=={**policy,'workspace':W}
    save(OUT/'receipt.json',report)

def main(apply=False,limit=0):
    groups,headers,orders,flows=load()
    engine=create_engine(store.database_url(),connect_args={'timeout':15})
    result={};counts=Counter()
    if apply:
        with (OUT/'订单核对.csv').open(encoding='utf-8-sig') as f:
            audit={(v[0],v[1]):v[3:] for v in list(csv.reader(f))[1:]}
        if set(audit)!=set(groups):raise RuntimeError('INCOMPLETE_AUDIT')
        if limit or (OUT/'receipt.json').exists():raise RuntimeError('APPLY_REQUIRES_NEW_COMPLETE_RUN')
        if not all((PROOF/(shop+'o'+oid)).exists() for shop,oid in groups):raise RuntimeError('INCOMPLETE_COHORT')
        db=readonly(Path(store.database_url()[10:]).absolute())
        baseline={t:fingerprint(db,t) for t in (finance.records.name,finance.summaries.name)}
        db.close()
        with transaction(engine) as conn:rule.authorize_policy(conn,W,rule.FLOW_POLICY)
    for (shop,oid),items in groups.items():
        dest=OUT/'verified'/oid
        if dest.exists():continue
        if not (PROOF/(shop+'o'+oid)).exists():continue
        try:
            with engine.connect() as conn:
                plans,evidence=check(shop,oid,items,headers,orders,flows,conn)
        except (rule.RecheckRequired,raw.LedgerError,finance.ReviewRequired,FileNotFoundError) as e:
            reason=getattr(e,'code',type(e).__name__)
            result[oid]=dict(shop=shop,reason=reason,fields=getattr(e,'paths',[]))
            if apply:result[oid]['audit']=audit[shop,oid]
            counts[reason]+=1
        else:
            if apply:
                with transaction(engine) as conn:
                    ids=[rule.apply(conn,p,evidence) for p in plans]
                with engine.connect() as conn:
                    for p,i in zip(plans,ids):
                        event=store.get(i,rule.HISTORY_KIND,W,conn)
                        clause=raw.key_clause(finance.summaries,W,shop,order_id=oid,sku_id=p['key']['sku_id'])
                        saved=dict(conn.execute(select(finance.summaries).where(*clause)).mappings().one())
                        if raw.digest(saved)!=event['after_hash']:raise RuntimeError('COMMITTED_READBACK_MISMATCH')
                save(dest,dict(shop=shop,order_id=oid,history=ids))
            counts['updated' if apply else 'eligible']+=1
        if limit and sum(counts.values())>=limit:break
        if sum(counts.values())%250==0:print(counts,flush=True)
    save(OUT/('pending.json' if apply else 'check.json'),result)
    if apply:finish(engine,groups,result,baseline)
    print(counts,flush=True)
if __name__=='__main__':
    with (ROOT/'work/sku-statement-reconcile.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        main('--apply' in sys.argv,int(os.getenv('CHECK_LIMIT','0')))
