import asyncio
import hashlib
import json
from urllib.parse import parse_qs,urlsplit
import pytest
from test_shop import client, provider, tokens
from app import shop_api as api, shop_connections as grants, store, shop_read


def start(client, country='MY', **extra):
    response=client.post('/api/shop/authorizations',json={'country':country,**extra})
    assert response.status_code==202,response.text
    result=response.json()
    result['state']=parse_qs(urlsplit(result['authorization_url']).query)['state'][0]
    return result


def complete(client, grant):
    return client.get('/api/tiktokshop/callback',params={'state':grant['state'],'code':'fake-code'})


def test_add_isolated_preserves_legacy_and_requires_confirmation(client,monkeypatch):
    provider(monkeypatch)
    state=parse_qs(urlsplit(client.post('/api/shop/connect').json()['authorization_url']).query)['state'][0]
    client.get('/api/tiktokshop/callback',params={'state':state,'code':'fake-code'})
    original=api.connection('default')
    grant=start(client)
    assert api.connection('default')==original
    assert complete(client,grant).status_code==200
    rows=client.get('/api/shop/authorizations').json()
    assert next(r for r in rows['connections'] if r['id']==grant['connection_id'])['status']=='pending_confirmation'
    assert api.connection('default')==original
    response=client.post('/api/shop/authorizations/'+grant['connection_id']+'/confirm')
    assert response.status_code==200,response.text
    rows=client.get('/api/shop/authorizations').json()
    assert len(rows['countries'][0]['shops'])==2
    assert len(asyncio.run(api.shops('default'))['shops'])==1
    assert client.get('/api/shop/authorizations',headers={'X-Shop-ID':'other'}).json()['connections']==[]
    assert client.post('/api/shop/authorizations/'+grant['connection_id']+'/confirm',headers={'X-Shop-ID':'other'}).status_code==400


def test_country_mismatch_and_failure_never_activate(client,monkeypatch):
    provider(monkeypatch)
    grant=start(client,'MX')
    assert complete(client,grant).status_code==200
    assert client.post('/api/shop/authorizations/'+grant['connection_id']+'/confirm').status_code==400
    with pytest.raises(api.ShopError):asyncio.run(api.shops('default'))
    assert client.get('/api/shop/authorizations').json()['countries']==[]
    assert complete(client,grant).status_code==400


def test_connections_refresh_and_disconnect_independently(client,monkeypatch):
    provider(monkeypatch)
    one,two=start(client),start(client)
    for g in (one,two):
        assert complete(client,g).status_code==200
        assert client.post('/api/shop/authorizations/'+g['connection_id']+'/confirm').status_code==200
    client.delete('/api/shop/authorizations/'+one['connection_id'])
    with grants.selected('default',two['connection_id']):
        result=asyncio.run(api._shops_single('default'))
        assert result['shops'][0]['id']=='123'
    assert asyncio.run(api.shops('default'))['shops'][0]['connection_id']==two['connection_id']
    assert grants.connection_for_shop('default','123')==two['connection_id']


def test_custom_credentials_encrypted_and_validation_redacted(client,monkeypatch):
    secret='fake-secret'
    grant=start(client,application='custom',app_key='fake-key',app_secret=secret,
                authorization_url='https://services.tiktokshop.com/open/authorize?service_id=222',
                redirect_uri='https://custom.test/api/tiktokshop/callback')
    stored=store.get(grant['connection_id'],'shop_grant','default')
    assert secret not in json.dumps(stored)
    provider(monkeypatch)
    wrong=client.post('/api/shop/complete-redirect',json={'callback_url':'https://example.test/api/tiktokshop/callback?state='+grant['state']+'&code=fake-code'})
    assert wrong.status_code==400
    ok=client.post('/api/shop/complete-redirect',json={'callback_url':'https://custom.test/api/tiktokshop/callback?state='+grant['state']+'&code=fake-code'})
    assert ok.status_code==200,ok.text
    assert secret not in client.get('/api/shop/authorizations').text
    invalid=client.post('/api/shop/authorizations',json={'country':'MX','application':'custom','app_secret':'NEVER_ECHO_THIS'})
    assert invalid.status_code==422
    assert 'NEVER_ECHO_THIS' not in invalid.text


def test_disconnect_one_does_not_consume_other_pending_state(client):
    one,two=start(client),start(client)
    client.delete('/api/shop/authorizations/'+one['connection_id'])
    assert store.get(hashlib.sha256(two['state'].encode()).hexdigest(),'shop_oauth_state','_oauth')
    assert not store.get(hashlib.sha256(one['state'].encode()).hexdigest(),'shop_oauth_state','_oauth')


def test_untrusted_authorization_url_rejected(client):
    response=client.post('/api/shop/authorizations',json={'country':'MX','application':'custom','app_key':'fake','app_secret':'secret','authorization_url':'https://evil.test/open/authorize?service_id=1','redirect_uri':'https://app.test/api/tiktokshop/callback'})
    assert response.status_code==400
    assert store.list_records('shop_grant','default')==[]


def test_parallel_shop_reads_route_to_correct_grant(client,monkeypatch):
    import time
    one,two=start(client,'MX'),start(client,'MY')
    for grant,shop_id,region,token in [(one,'101','MX','mx-token'),(two,'202','MY','my-token')]:
        with grants.selected('default',grant['connection_id']):
            cfg=api.config()
            with store.db(write=True) as conn:
                item=api.connection('default',conn)
                item['status']='connected'
                api.store_tokens(conn,'default',item,cfg,tokens(access_token=token),[{'id':shop_id,'name':region,'region':region,'cipher':region+'-cipher'}])
            meta=grants.metadata('default',grant['connection_id']);meta['confirmed_at']=time.time();store.save(meta,'shop_grant','default')
    seen=[]
    async def request(url,**kwargs):
        await asyncio.sleep(0.001)
        expected='mx-token' if kwargs['params']['shop_cipher']=='MX-cipher' else 'my-token'
        assert kwargs['headers']['x-tts-access-token']==expected
        assert kwargs['params']['sign']==api.sign(shop_read.PATHS['products'],kwargs['params'],kwargs['content'],'fake-secret')
        seen.append(expected)
        return {'code':0,'data':{'products':[]}}
    monkeypatch.setattr(api,'request_json',request)
    async def run():
        return await asyncio.gather(*(shop_read.post('default',{'id':id},'products',{}) for id in ('101','202')))
    asyncio.run(run())
    assert set(seen)=={'mx-token','my-token'}
    assert api._selection.get() is None
    from app import analytics_sources
    assert {s['id'] for s in analytics_sources.shops('default')}=={'101','202'}
    async def analytics_remote(url,**kwargs):
        expected='mx-token' if kwargs['params']['shop_cipher']=='MX-cipher' else 'my-token'
        assert kwargs['headers']['x-tts-access-token']==expected
        return {'code':0,'data':{}}
    monkeypatch.setattr(api,'request_json',analytics_remote)
    async def dashboards():
        return await asyncio.gather(*(analytics_sources.request('default',id,'/order/202309/orders/search',{}, {}) for id in ('101','202')))
    assert len(asyncio.run(dashboards()))==2
    with pytest.raises(api.ShopError):asyncio.run(shop_read.post('other',{'id':'101'},'products',{}))


def test_unconfirmed_authorized_grant_never_used_for_queries(client,monkeypatch):
    grant=start(client)
    with grants.selected('default',grant['connection_id']):
        cfg=api.config()
        with store.db(write=True) as conn:
            item=api.connection('default',conn);item['status']='authorized'
            api.store_tokens(conn,'default',item,cfg,tokens(),[{'id':'123','name':'pending','region':'MY','cipher':'secret'}])
    with pytest.raises(api.ShopError):asyncio.run(api.shops('default'))
    with pytest.raises(api.ShopError):grants.connection_for_shop('default','123')


def test_eu_groups_actual_member_country_and_long_workspace(client,monkeypatch):
    provider(monkeypatch)
    grant=start(client,'EU')
    assert complete(client,grant).status_code==200
    with grants.selected('default',grant['connection_id']):
        cfg=api.config()
        with store.db(write=True) as conn:
            item=api.connection('default',conn); data=api.unseal(item['sealed'],cfg)
            data['shops'][0]['region']='FR'
            api.store_tokens(conn,'default',item,cfg,data['tokens'],data['shops'])
    assert client.post('/api/shop/authorizations/'+grant['connection_id']+'/confirm').status_code==200
    result=client.get('/api/shop/authorizations').json()
    assert result['countries'][0]['country']=='EU'
    assert result['countries'][0]['shops'][0]['region']=='FR'
    assert next(m for m in result['markets'] if m['country']=='EU')['authorized']
    with api.using_connection('x'*64,grant['connection_id']):
        assert len(api.connection_key('x'*64))<=100
        assert api.connection_key('other')=='shop:other'


def test_country_suffix_callback_is_supported_and_exactly_matched(client,monkeypatch):
    provider(monkeypatch)
    grant=start(client,application='custom',app_key='fake-key',app_secret='fake-secret',
                authorization_url='https://services.tiktokshop.com/open/authorize?service_id=222',
                redirect_uri='https://custom.test/api/tiktokshop/callback/mx')
    wrong=client.post('/api/shop/complete-redirect',json={'callback_url':'https://custom.test/api/tiktokshop/callback?state='+grant['state']+'&code=fake-code'})
    assert wrong.status_code==400
    response=client.post('/api/shop/complete-redirect',json={'callback_url':'https://custom.test/api/tiktokshop/callback/mx?state='+grant['state']+'&code=fake-code'})
    assert response.status_code==200,response.text
    assert client.get('/api/tiktokshop/callback/mx').status_code==200


def test_confirmation_registers_dashboard_and_initial_order_finance_sync(client,monkeypatch):
    from app import analytics_sources as sources, analytics_sync
    provider(monkeypatch)
    grant=start(client,'MX')
    assert complete(client,grant).status_code==200
    assert sources.shops('default')==[]
    with grants.selected('default',grant['connection_id']):
        cfg=api.config()
        with store.db(write=True) as conn:
            item=api.connection('default',conn);data=api.unseal(item['sealed'],cfg)
            data['shops'][0]['region']='MX'
            api.store_tokens(conn,'default',item,cfg,data['tokens'],data['shops'])
    for _ in range(2):assert client.post('/api/shop/authorizations/'+grant['connection_id']+'/confirm').status_code==200
    shops=sources.shops('default')
    assert len(shops)==1 and shops[0]['region']=='MX' and shops[0]['currency']=='MXN'
    assert shops[0]['timezone']=='America/Mexico_City'
    assert len(store.list_records('shop_sync_start','default'))==1
    analytics_sync.bootstrap();analytics_sync.bootstrap()
    jobs=store.list_records('analytics_job','default')
    assert len(jobs)==1
    assert {u['source'] for u in jobs[0]['units']}=={'orders','finance'}
    assert store.get(grant['connection_id'],'shop_sync_start','default')['status']=='queued'
    assert len(store.list_records('analytics_poll','default'))==1
    assert sources.shops('other')==[]
