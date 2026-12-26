from reconcile_sku_statements import *
from itertools import islice

class ThreadClient:
    def __init__(self,http):self.http=http
    async def request(self,*args,**kwargs):
        return await asyncio.to_thread(self.http.request,*args,**kwargs)

async def fetch(out, candidates=None):
    db=readonly(Path(store.database_url()[10:]).absolute())
    client=Client(credentials(db,'default'))
    client.interval=.11
    db.close()
    data=json.loads((ROOT/'work/sku-statement-reconcile/20261218-apply/receipt.json').read_text())
    shops=defaultdict(lambda:defaultdict(set))
    for x in data['results']:
        if candidates is not None and (x['shop_id'],x['order_id']) not in candidates:continue
        shops[x['shop_id']][x['old'],x['new']].add(x['order_id'])
    prev=raw.unseal(json.loads((ROOT/'work/sku-statement-reconcile/20261218-apply/api-evidence-sealed.json').read_text())['sealed'])
    dates={(p['shop_id'],v['id']):v['statement_time'] for p in prev for v in p['response']['data'].get('statements',[])}
    with httpx.Client(trust_env=False,timeout=30,follow_redirects=False) as http:
        token=api.request_client.set(ThreadClient(http))
        try:
            for shop,groups in shops.items():
                ts=[dates[shop,b] for a,b in groups]
                headers,at=await client.statements(shop,min(ts),max(ts)+86400)
                save(out/(shop+'.headers'),{'sealed':raw.seal([headers,at])})
                print(shop,len(headers),flush=True)
                tasks=list(dict.fromkeys(k for pair,ids in groups.items() for k in
                    ([('s',sid) for sid in pair]+[('o',oid) for oid in sorted(ids)])))
                async def get_one(key):
                    kind,i=key
                    path=out/(shop+kind+i)
                    if path.exists() and 0<=time.time()-path.stat().st_mtime<420:return
                    try:
                        if kind=='s':v=await client.flows(shop,i)
                        else:v=await client.get(shop,f'/finance/202501/orders/{i}/statement_transactions',{})
                        save(path,{'sealed':raw.seal(v)})
                    except Exception as exc:
                        print('error',kind,i,getattr(exc,'failure_code',type(exc).__name__),flush=True)
                for j in range(0,len(tasks),40):
                    if time.time()-at>330:
                        headers,at=await client.statements(shop,min(ts),max(ts)+86400)
                        save(out/(shop+'.headers'),{'sealed':raw.seal([headers,at])})
                    await asyncio.gather(*(get_one(k) for k in tasks[j:j+40]))
                    client.evidence.clear()
                    if j%100==0:print(shop,min(j+40,len(tasks)),len(tasks),flush=True)
        finally:api.request_client.reset(token)
if __name__=='__main__':asyncio.run(fetch(Path(sys.argv[1])))
