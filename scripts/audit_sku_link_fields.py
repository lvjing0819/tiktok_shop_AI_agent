"""Read-only diagnostic. Highlight zero additions separately without authorizing them."""
from apply_verified_sku_links import OUT,PROOF,load,read,rule,raw,Counter,defaultdict,csv,save
from decimal import Decimal

ZERO_PATHS = rule.ZERO_PATHS

def differences(x,y,ignore):
    zero=set()
    for path in ZERO_PATHS:
        *prefix,k=path.split('.')
        a,b=x,y
        for name in prefix:
            a=a.get(name,{}) if isinstance(a,dict) else {}
            b=b.get(name,{}) if isinstance(b,dict) else {}
        if isinstance(a,dict) and isinstance(b,dict) and k not in a and b.get(k)=='0':zero.add(path)
    fields=set(rule.different_paths(x,y))-{ignore}-zero
    return zero,fields

def compare(rows,new,key,ignore):
    before=defaultdict(list);after=defaultdict(list)
    for r in rows:before[key(r)].append(r)
    for r in new:after[key(r)].append(r)
    extra=set();fields=set()
    for k in before.keys() | after.keys():
        if len(before[k])!=1 or len(after[k])!=1:
            fields.add('requires_individual_matching')
            continue
        z,f=differences(before[k][0],after[k][0],ignore)
        extra.update(z);fields.update(f)
    return extra,fields

def main():
    groups,headers,orders,flows=load()
    refs={};current={};results=[]
    for (shop,oid),items in groups.items():
        path=PROOF/(shop+'o'+oid)
        if not path.exists():continue
        if shop not in current:current[shop]=read(PROOF/(shop+'.headers'))[0]
        old=orders[shop,oid];new=read(path)['response']['data']
        order_fields=set(rule.different_paths({k:v for k,v in old.items() if k!='sku_transactions'},
            {k:v for k,v in new.items() if k!='sku_transactions'}))
        def sku_key(r):return (r.get('sku_id'),r.get('revenue_amount'))
        zeros,fields=compare(old['sku_transactions'],new.get('sku_transactions',[]),sku_key,'statement_id')
        flow_fields=set();flow_zeros=set();hdr=set()
        for t in items:
            a,b=t['old'],t['new']
            try:rule.check_header(headers[shop,a],current[shop].get(b),a,b)
            except rule.RecheckRequired as e:hdr.update(e.paths or [e.code])
            if (shop,b) not in refs:
                file=PROOF/(shop+'s'+b)
                if not file.exists():flow_fields.add('missing_flow');continue
                refs[shop,b]=[r for pg in read(file) for r in pg['response']['data'].get('transactions',[])]
            def relevant(r):return rule.linked(r,oid)
            def native_key(r):return r.get('order_id') or r.get('adjustment_id')
            z,f=compare(filter(relevant,flows[shop,a]),filter(relevant,refs[shop,b]),native_key,'id')
            flow_zeros.update(z);flow_fields.update(f)
        results.append([shop,oid,len(items),len(zeros),len(flow_zeros),*[' | '.join(sorted(s)) for s in (hdr,order_fields,fields,flow_fields)]])
    with (OUT/'订单核对.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f);w.writerow(['店铺ID','订单ID','SKU行数','SKU新增零值字段数','流水新增零值字段数','结算单其他差异','订单其他差异','SKU其他差异','流水其他差异']);w.writerows(results)
    print('orders',len(results),'breakdown',Counter((r[3],r[4],any(r[5:])) for r in results))
    print('changes',Counter(k for r in results for col in r[5:] for k in col.split(' | ') if k).most_common(20))
if __name__=='__main__':main()
