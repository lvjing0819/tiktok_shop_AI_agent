import sqlite3
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import creblock as cb


def test_roundtrip_and_recovery(tmp_path,monkeypatch):
    monkeypatch.setattr(cb,'HOME',tmp_path/'Mac')
    monkeypatch.setattr(cb,'BACKUPS',tmp_path/'drive')
    monkeypatch.setattr(cb,'connected',lambda:True)
    app=FastAPI()
    app.include_router(cb.router(lambda:'default'))
    url='/api/creblock'
    assert TestClient(app).get(url).status_code==403
    with TestClient(app,client=('127.0.0.1',12)) as c:
        a,b=[c.post(url,json=dict(title=x,text='原文')).json() for x in ['场景','动作']]
        assert c.post(url,json=dict(title='无效',parts=['x'])).status_code==422
        group=c.post(url,json=dict(title='组合',parts=[b,a,b])).json()
        assert c.post(url+'/star/'+group,json={}).is_success
        rows=c.get(url).json()['items']
        assert len(rows)==3 and rows[0]['parts']==[b,a,b] and rows[0]['star']
        name=c.post(url+'/backup',json={}).json()
        assert cb.snapshot(False)==name
        file=cb.BACKUPS/name
        assert cb.verify(file,tmp_path/'restore')==3
        with sqlite3.connect(tmp_path/'restore') as db:
            assert [x[0] for x in db.execute('select child from parts order by pos')]==[b,a,b]
        monkeypatch.setattr(cb,'connected',lambda:False)
        assert c.post(url+'/backup',json={}).status_code==503
        assert c.get(url).json()['items']==rows
