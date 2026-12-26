"""Read back committed references and compare all financial values to the sealed history."""
import base64,zlib
from reconcile_zero_fields import RUN,BASE
from apply_verified_sku_links import *


def verify():
    import sys
    supplement='--supplement' in sys.argv
    folder=RUN.parent/'20261221-v5' if supplement else RUN
    policy=rule.SUPPLEMENT_POLICY if supplement else rule.ZERO_POLICY
    report=json.loads((folder/'receipt.json').read_text())
    pending=json.loads((folder/'pending.json').read_text())
    previous=json.loads(PREV.read_text())['results']
    if supplement:
        prior=json.loads((folder.parent/'20261221-v4/pending.json').read_text())
        previous=[r for r in previous if r['order_id'] in prior]
        assert len({r['order_id'] for r in previous})==519
    db=readonly(Path(store.database_url()[10:]).absolute())
    for k,v in report['after'].items():assert fingerprint(db,k)==v
    assert report['before'][finance.records.name]==report['after'][finance.records.name]
    schema=finance.summaries
    engine=create_engine(store.database_url())
    counts=Counter();updated={};notices={}
    with engine.connect() as conn:
        assert store.get(report['id'],'sku_statement_run',W,conn)==report
        assert store.get(policy['id'],rule.POLICY_KIND,W,conn)=={**policy,'workspace':W}
        saved={(v['shop_id'],v['order_id'],v['sku_id']):dict(v) for v in conn.execute(select(schema).where(schema.c.workspace==W)).mappings()}
    for k,payload in db.execute("select kind,payload from records_v2 where shop=? and kind in (?,?)",(W,rule.HISTORY_KIND,'financial_decision')):
        event=json.loads(payload)
        if k=='financial_decision':
            if event.get('latest_review_policy')==policy['id']:
                assert event['status']=='pending'
                notices.update(raw.unseal(event['latest_review_sealed']))
            continue
        if event.get('policy')!=policy['id']:continue
        key=event['shop_id'],event['order_id'],event['sku_id']
        assert key not in updated
        blob=raw.unseal(event['sealed'])
        before,after=blob['before'],blob['after']
        assert saved[key]==after and raw.digest(after)==event['after_hash'] and raw.digest(before)==event['before_hash']
        ev=json.loads(zlib.decompress(base64.b64decode(blob['evidence']['zlib_base64'])))
        assert raw.digest([ev[k] for k in ('before_order','after_order','old_statements','new_statements','flow_pages','historical_flows')])==event['evidence_hash']
        for col in before:
            if col not in (*rule.DEFINITION['changed_columns'],'source_hash','calculated_at'):assert before[col]==after[col]
        def details(row):return [{k:v for k,v in d.items() if k!='statement_id'} for d in row['adjustment_details'] or []]
        assert details(before)==details(after)
        updated[key]=(before['base_statement_id'],after['base_statement_id'])
    assert notices==pending and len(updated)==report['updated_skus']
    reasons={'SKU_FINANCIAL_FIELDS_CHANGED':'SKU 财务明细变化','NATIVE_FLOW_DETAILS_CHANGED':'流水明细变化',
        'INCOMPLETE_STATEMENT_HEADERS':'付款信息不完整','STATEMENT_FIELDS_CHANGED':'结算单信息变化',
        'STALE_API_EVIDENCE':'实时证据过期','RAW_LEDGER_DIFFERS_FROM_PLATFORM':'当前原始表与平台流水有差异',
        'ORDER_FINANCIAL_FIELDS_CHANGED':'订单财务字段变化'}
    with (folder/('本次519笔明细.csv' if supplement else '关联更新明细.csv')).open('w',encoding='utf-8-sig',newline='') as file:
        w=csv.writer(file);w.writerow(['市场','订单ID','SKU ID','原结算单ID','候选结算单ID','回读结算单ID','执行结果','待确认原因'])
        for x in previous:
            key=x['shop_id'],x['order_id'],x['sku_id']
            actual=saved[key]['base_statement_id']
            if key in updated:
                assert updated[key]==(x['old'],x['new']) and key[1] not in pending
                status='已更新并核验';reason=''
            else:
                assert actual==x['old']
                status='待确认';code=pending[key[1]]['reason'];reason=reasons.get(code,code)
                if supplement:reason+=' · '+', '.join(pending[key[1]].get('fields',[]))
            market='马来西亚' if key[0]=='7495759777355958500' else '泰国'
            counts[market,status]+=1
            w.writerow([market,*key[1:],x['old'],x['new'],actual,status,reason])
    print(counts,Counter(s for s,o in {(s,o) for s,o,k in updated}),Counter(r['reason'] for r in pending.values()))
    save(folder/'verification.json',dict(verified_skus=len(updated),pending_orders=len(pending),raw_unchanged=True,notifications_verified=True,amounts_unchanged=True))
if __name__=='__main__':verify()
