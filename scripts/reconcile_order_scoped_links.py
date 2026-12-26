"""Recheck only the 48 pending native-flow differences in the previous batch."""
import reconcile_zero_fields as runner
from reconcile_zero_fields import *

PRIOR=RUN
DEST=PRIOR.parent/'20261221-v4'


def reconcile(apply, supplement=False, zero_net=False):
    prior=DEST if supplement else PRIOR
    dest=PRIOR.parent/'20261221-v5' if supplement else DEST
    policy=rule.SUPPLEMENT_POLICY if supplement else rule.ZERO_POLICY
    if zero_net:
        prior,dest,policy=DEST.parent/'20261221-v5',DEST.parent/'20261221-v6',rule.ZERO_NET_POLICY
    batch.OUT=runner.RUN=dest
    batch.PROOF=dest/'proof'
    if (dest/'receipt.json').exists() or (dest/'verified').exists():
        raise RuntimeError('Inspect completed writes before rerunning')
    previous=json.loads((prior/'receipt.json').read_text())
    result=json.loads((prior/'pending.json').read_text())
    groups,headers,orders,flows=load()
    groups={k:v for k,v in groups.items() if k[1] in result and result[k[1]]['shop']==k[0]}
    with (BASE/'零值试算.csv').open(encoding='utf-8-sig') as f:
        candidates={(s,o) for s,o,_,why in csv.reader(f) if why=='NATIVE_FLOW_DETAILS_CHANGED'}
    if zero_net:
        candidates={k for k in groups if k[0]=='8647515569147970788' and result[k[1]]['reason']=='INCOMPLETE_STATEMENT_HEADERS'}
        if len(candidates)!=5 or len(groups)!=6:raise RuntimeError('Cohort changed')
    elif supplement:
        candidates=set(groups)
        if len(groups)!=519:raise RuntimeError('Cohort changed')
    elif len(candidates)!=48 or len(groups)!=540 or not candidates<=groups.keys():raise RuntimeError('Cohort changed')
    engine=create_engine(store.database_url(),connect_args={'timeout':15})
    baseline=previous['after']
    if apply:
        if supplement or zero_net:
            preview=json.loads((dest/'preview.json').read_text())
            candidates={(s,o) for s,o in candidates if o in preview['passed']}
            result.update(preview['pending'])
        db=readonly(Path(store.database_url()[10:]).absolute())
        if any(fingerprint(db,t)!=v for t,v in baseline.items()):raise RuntimeError('Source changed')
        db.close()
        with transaction(engine) as conn:rule.authorize_policy(conn,W,policy)
    counts=Counter()
    for s,o in sorted(candidates):
        try:runner.execute(engine,s,o,groups[s,o],headers,orders,flows,apply,policy=policy)
        except (raw.LedgerError,finance.ReviewRequired,FileNotFoundError) as exc:
            code=getattr(exc,'code',type(exc).__name__)
            result[o].update(reason=code,fields=getattr(exc,'paths',[]))
            counts[code]+=1
        else:
            counts['updated' if apply else 'eligible']+=1
            del result[o]
    print(counts,flush=True)
    if not apply:
        save(dest/'preview.json',dict(pending=result,passed=sorted([o for s,o in candidates if o not in result])))

    if apply:
        save(dest/'pending.json',result)
        batch.finish(engine,groups,result,baseline,policy)
        with (prior/'关联更新明细.csv').open(encoding='utf-8-sig') as f:rows=list(csv.reader(f))
        with engine.connect() as conn:
            notices={}
            for v in conn.execute(select(store.records.c.payload).where(store.records.c.shop==W,store.records.c.kind=='financial_decision')).scalars():
                notice=json.loads(v)
                if notice.get('latest_review_policy')==policy['id']:
                    notices.update(raw.unseal(notice['latest_review_sealed']))
            assert notices==result
            for row in rows[1:]:
                if row[6]!='待确认':continue
                if row[1] in result:
                    if zero_net and row[0]=='泰国':
                        entry=result[row[1]]
                        row[7]=entry['reason']+' '+' '.join(entry.get('fields',[]))
                    continue
                s='7495759777355958500' if row[0]=='马来西亚' else '8647515569147970788'
                oid,sku=row[1:3]
                assert (s,oid) in candidates
                proof=json.loads((dest/'verified'/oid).read_text())
                events=[store.get(i,rule.HISTORY_KIND,W,conn) for i in proof['history']]
                event=next(v for v in events if v['sku_id']==sku)
                blob=raw.unseal(event['sealed'])
                before,after=blob['before'],blob['after']
                assert before['base_statement_id']==row[3] and after['base_statement_id']==row[4]
                for col in before:
                    if col not in (*rule.DEFINITION['changed_columns'],'source_hash','calculated_at'):assert before[col]==after[col]
                def amounts(record):return [{k:v for k,v in d.items() if k!='statement_id'} for d in record['adjustment_details'] or []]
                assert amounts(before)==amounts(after)
                row[5:]=[after['base_statement_id'],'已更新并核验','']
        with (dest/'关联更新明细.csv').open('w',encoding='utf-8-sig',newline='') as f:csv.writer(f).writerows(rows)
        print(Counter((r[0],r[6]) for r in rows[1:]),Counter(r['reason'] for r in result.values()))

if __name__=='__main__':
    with (ROOT/'work/sku-statement-reconcile.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        reconcile('--apply' in sys.argv,'--supplement' in sys.argv,'--zero-net' in sys.argv)
