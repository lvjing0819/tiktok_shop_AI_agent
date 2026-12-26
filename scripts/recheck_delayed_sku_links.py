"""Only process entries skipped because the corresponding API response was still arriving."""
from reconcile_zero_fields import *
from sku_recheck_fetch import fetch


def retry():
    batch.OUT=RUN;batch.PROOF=PROOFS
    report=json.loads((RUN/'receipt.json').read_text())
    if report['id']!=rule.ZERO_POLICY['id']+'-run':raise RuntimeError('Already retried')
    result=json.loads((RUN/'pending.json').read_text())
    keys={(v['shop'],oid) for oid,v in result.items() if v['reason'] in ('FileNotFoundError','STALE_API_EVIDENCE','MISSING_API_EVIDENCE')}
    if not keys:return
    save(RUN/'first-receipt.json',report)
    save(RUN/'first-pending.json',result)
    groups,headers,orders,flows=load()
    engine=create_engine(store.database_url(),connect_args={'timeout':15})
    if any((RUN/'verified'/o).exists() for _,o in keys):raise RuntimeError('Readback required')
    if any(not path.exists() or time.time()-path.stat().st_mtime>480 for s,o in keys for path in
        [PROOFS/(s+'.headers'),PROOFS/(s+'o'+o)]+[PROOFS/(s+'s'+item[f]) for item in groups[s,o] for f in ('old','new')]):
        asyncio.run(fetch(PROOFS,keys))
    for s,o in sorted(keys):
        try:execute(engine,s,o,groups[s,o],headers,orders,flows,True)
        except (raw.LedgerError,finance.ReviewRequired,FileNotFoundError) as exc:
            result[o].update(reason=getattr(exc,'code',type(exc).__name__),fields=getattr(exc,'paths',[]))
        else:del result[o]
    save(RUN/'pending.json',result)
    batch.finish(engine,groups,result,report['before'],rule.ZERO_POLICY,'-final')
    print('retried',len(keys),'pending',len(result))
if __name__=='__main__':
    with (ROOT/'work/sku-statement-reconcile.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        retry()
