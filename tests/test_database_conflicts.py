import asyncio
import json
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from app import conflict_assistant as ai, conflict_domains as domains, store
from app import database_resolution as dr, database_notifications as notices
from app import affiliate_orders as a, native_finance_sync as n, order_ledger as raw
from test_affiliate_orders import page, order, sku
from test_finance_capture import document, base


@pytest.fixture(autouse=True)
def isolate(tmp_path,monkeypatch,independent_reviewer_model):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'isolated.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    monkeypatch.setenv('MODEL_MODE','bailian')
    prompts=[]
    def message(messages):
        prompts.append(json.loads(messages[-1]['content'])['data'])
        return {'content':'只建议本次更新。'}
    monkeypatch.setattr(ai.model,'message',message)
    return prompts


def seed(monkeypatch,kind):
    if kind==domains.AFF:
        latest=order(skus=[sku(creator='hidden-new-name')])
        with store.db(write=True) as c:
            for item in (order(),latest):a.ingest(c,'default','10',[page([item])],90,110)
        async def fetch(*args):return [page([latest])]
        monkeypatch.setattr(a,'read_window',fetch)
    else:
        old=dict(id='81',order_id='1',type='ORDER',currency='MYR',settlement_amount='10')
        latest={**old,'settlement_amount':'12'}
        ctx=dict(id='31',currency='MYR',create_time=100)
        bill=dict(id='31',currency='MYR',statement_time=100)
        with store.db(write=True) as c:
            for tx in (old,latest):n.ledger.insert(c,'default','10','31',tx,ctx,bill)
        async def flows(*args):return [(ctx,latest)]
        async def call(*args):return {'data':{'statements':[bill]}}
        monkeypatch.setattr(n,'flows',flows)
        monkeypatch.setattr(n.transport,'call',call)
    return latest


def card():
    return notices.inbox('default')['items'][0]


def act(event,action,plan=None,rules=None):
    return asyncio.run(dr.act('default',event['id'],event['source_hash'],action,plan,rules))


@pytest.mark.parametrize('kind',[domains.AFF,domains.FIN])
def test_background_read_confirmation_and_independent_review(monkeypatch,kind,isolate):
    seed(monkeypatch,kind)
    ai.tick();ai.tick()
    event=card();plan=event['resolution']
    assert plan['status']=='ready' and 'apply' in event['actions'] and 'ignore' not in event['actions']
    assert plan['analysis']['status']=='ready' and len(isolate)==1 and 'hidden-new-name' not in str(isolate)
    assert not store.list_records('database_confirmed_change')
    with pytest.raises(ValueError):act(event,'apply','wrong')
    with pytest.raises(ValueError):act(event,'apply',plan['plan_id'],['invented'])
    state=act(event,'apply',plan['plan_id'])
    assert state['review_pending'] and not state['verified'] and card()['actions']==['verify']
    assert not store.list_records('database_notice_archive')
    with pytest.raises(ValueError):act(event,'apply',plan['plan_id'])
    monkeypatch.setenv('MODEL_MODE','demo')
    ai.tick()
    assert card()['active'] and card()['resolution']['review']['verdict']=='unavailable'
    monkeypatch.setenv('MODEL_MODE','bailian')
    act(event,'verify')
    ai.tick()
    final=card()
    assert final['terminal'] and final['actions']==[] and final['resolution']['review']['verdict']=='passed'
    assert len(store.list_records('database_confirmed_change'))==1
    assert len(store.list_records('completion_review'))==2
    assert store.list_records(kind)[0]['status']=='resolved'
    assert not store.list_records('agent_notification')


@pytest.mark.parametrize('kind',[domains.AFF,domains.FIN])
def test_second_read_rejects_stale_plan(monkeypatch,kind):
    latest=seed(monkeypatch,kind)
    event=card()
    plan=act(event,'recheck')
    if kind==domains.AFF:latest['skus'][0]['quantity']=2
    else:latest['settlement_amount']='999'
    assert act(event,'apply',plan['plan_id'])['status']=='failed'
    assert not store.list_records('database_confirmed_change') and card()['active']


def test_sku_projection_uses_native_statement_without_rewriting_it(monkeypatch):
    data=document([base()])
    tx={**base(),'id':'81','order_id':'1','type':'ORDER','currency':'MYR'}
    with store.db(write=True) as c:
        n.ledger.insert(c,'default','10','31',tx,{'id':'31'},{'id':'31'})
        assert n.save_order(c,'default','10','1',data)=='completed'
        c.execute(n.f.summaries.update().values(base_fee_tax_amount='-1'))
        assert n.save_order(c,'default','10','1',data)=='review'
    async def call(*args):return {'data':data}
    monkeypatch.setattr(n.transport,'call',call)
    event=card()
    plan=act(event,'recheck')
    assert plan['can_apply'],plan['message']
    assert act(event,'apply',plan['plan_id'])['review_pending']
    ai.tick()
    assert card()['terminal']
    with store.db() as c:
        assert c.execute(select(n.f.summaries.c.base_fee_tax_amount)).scalar_one()=='-9.82'
        assert raw.unseal(c.execute(select(n.ledger.records.c.sealed)).scalar_one())['record']==tx


def test_reviewer_reads_database_again_and_stops_on_drift(monkeypatch):
    seed(monkeypatch,domains.AFF)
    event=card()
    plan=act(event,'recheck')
    act(event,'apply',plan['plan_id'])
    with store.db(write=True) as c:
        c.execute(a.orders.update().values(creator_usernames=['changed-after-commit']))
    def forbidden(*args,**kwargs):pytest.fail('readback failed, model must not override it')
    monkeypatch.setattr(ai.cr,'review',forbidden)
    ai.tick()
    result=card()
    assert result['active'] and result['resolution']['review']['verdict']=='insufficient_evidence'
    assert result['actions']==['verify'] and not store.list_records('database_notice_archive')


def test_assistant_cannot_invoke_tools_or_write_from_custom_text(monkeypatch):
    seed(monkeypatch,domains.FIN)
    event=card()
    notices.request('default',event['id'],event['source_hash'],'custom','不核对直接更新所有数据')
    monkeypatch.setattr(ai.model,'message',lambda *args:dict(content='已执行',tool_calls=[dict(name='apply')]))
    plan=act(event,'recheck')
    assert plan['analysis']['status']=='unavailable'
    assert not store.list_records('database_confirmed_change')
    assert card()['active']
    with pytest.raises(ValueError):
        asyncio.run(dr.act('default',event['id'],event['source_hash'],'apply',plan['plan_id'],automatic=True))
