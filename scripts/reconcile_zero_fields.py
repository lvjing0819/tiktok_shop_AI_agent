"""One-time reconciliation, restricted to pre-screened orders in the v2 receipt."""
import apply_verified_sku_links as batch
from apply_verified_sku_links import *
from sqlalchemy import update

BASE=batch.OUT
RUN=BASE.parent/'20261221-v3'
PROOFS=RUN/'proof'


def execute(engine,shop,oid,items,headers,orders,flows,apply,*,policy=rule.ZERO_POLICY):
    with engine.connect() as conn:
        plans,e=batch.check(shop,oid,items,headers,orders,flows,conn,allow_zero=True,allow_supplement=policy in (rule.SUPPLEMENT_POLICY,rule.ZERO_NET_POLICY),zero_net=policy is rule.ZERO_NET_POLICY)
    if not apply:return
    with transaction(engine) as conn:
        ids=[rule.apply(conn,p,e) for p in plans]
    with engine.connect() as conn:
        for p,i in zip(plans,ids):
            event=store.get(i,rule.HISTORY_KIND,W,conn)
            clause=raw.key_clause(finance.summaries,W,shop,order_id=oid,sku_id=p['key']['sku_id'])
            saved=dict(conn.execute(select(finance.summaries).where(*clause)).mappings().one())
            if event['policy']!=policy['id'] or raw.digest(saved)!=event['after_hash']:
                raise RuntimeError('COMMITTED_READBACK_MISMATCH')
    save(RUN/'verified'/oid,dict(shop=shop,order_id=oid,history=ids))


def main(apply):
    batch.OUT=RUN;batch.PROOF=PROOFS
    if (RUN/'receipt.json').exists():raise RuntimeError('RUN_COMPLETED')
    with (BASE/'零值试算.csv').open(encoding='utf-8-sig') as f:
        candidates={(r[0],r[1]) for r in csv.reader(f) if r[-1].startswith('通过')}
    groups,headers,orders,flows=load()
    assert len(candidates)==2846 and candidates<=set(groups)
    result={k:v for k,v in json.loads((BASE/'pending.json').read_text()).items() if (v['shop'],k) not in candidates}
    assert len(result)==540
    engine=create_engine(store.database_url(),connect_args={'timeout':15})
    if apply:
        db=readonly(Path(store.database_url()[10:]).absolute())
        base=json.loads((BASE/'receipt.json').read_text())['after']
        if fingerprint(db,finance.records.name)!=base[finance.records.name]:raise RuntimeError('RAW_CHANGED')
        if not (RUN/'verified').exists() and fingerprint(db,finance.summaries.name)!=base[finance.summaries.name]:
            raise RuntimeError('SKU_CHANGED')
        db.close()
        with transaction(engine) as conn:rule.authorize_policy(conn,W,rule.ZERO_POLICY)
    pending={(s,o) for s,o in candidates if not (RUN/'verified'/o).exists()}
    counts=Counter()
    while pending:
        ready=[]
        for s,o in pending:
            path=PROOFS/(s+'o'+o)
            if path.exists() and ((RUN/'fetch.done').exists() or all(
                (PROOFS/(s+'s'+t[field])).exists() for t in groups[s,o] for field in ('old','new'))):
                ready.append((path.stat().st_mtime,s,o))
        if not ready:
            if not apply or (RUN/'fetch.done').exists():break
            time.sleep(2);continue
        for _,s,o in sorted(ready):
            try:execute(engine,s,o,groups[s,o],headers,orders,flows,apply)
            except (raw.LedgerError,finance.ReviewRequired,FileNotFoundError) as err:
                why=getattr(err,'code',type(err).__name__)
                result[o]=dict(shop=s,reason=why,fields=getattr(err,'paths',[]))
                counts[why]+=1
            else:counts['verified' if apply else 'eligible']+=1
            pending.remove((s,o))
            if sum(counts.values())%100==0:print(counts,flush=True)
            if not apply and sum(counts.values())==25:print(counts);return
    print(counts,flush=True)
    if apply:
        for s,o in pending:result[o]=dict(shop=s,reason='MISSING_API_EVIDENCE')
        save(RUN/'pending.json',result)
        batch.finish(engine,groups,result,base,rule.ZERO_POLICY)


if __name__=='__main__':
    with (ROOT/'work/sku-statement-reconcile.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        main('--apply' in sys.argv)
