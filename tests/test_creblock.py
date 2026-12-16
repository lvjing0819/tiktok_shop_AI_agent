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


def test_scheduled_backup_and_versions(tmp_path,monkeypatch):
    monkeypatch.setattr(cb,'HOME',tmp_path/'mac')
    monkeypatch.setattr(cb,'BACKUPS',tmp_path/'usb')
    monkeypatch.setattr(cb,'connected',lambda:True)
    app=FastAPI()
    app.include_router(cb.router(lambda:'default'))
    url='/api/creblock'
    with TestClient(app,client=('127.0.0.1',1)) as c:
        a=c.post(url,json={'title':'原稿','text':'原句'}).json()
        c.post(url,json={'title':'修订','text':'新句','base':a})
        cb.tick()
        state=c.get(url).json()
        assert state['items'][0]['base']==a and state['health']['count']==2
        assert c.post(url+'/recover/'+state['latest'],json={}).json()['count']==2
        assert c.post(url+'/recover/invalid',json={}).status_code==404
        monkeypatch.setattr(cb,'connected',lambda:False)
        cb.tick()
        assert cb.health()['error']
        monkeypatch.setattr(cb,'connected',lambda:True)
        cb.tick()
        assert not cb.health()['error']
    now=cb.datetime.now()
    names=[(now-cb.timedelta(days=i)).strftime('cb-%Y%m%d-%H%M%S-%f.zip') for i in range(240)]
    kept=cb.retention(names,now)
    assert set(names[:7])<=kept and 10<len(kept)<20


def test_corrupt_copy_never_replaces_live(tmp_path,monkeypatch):
    monkeypatch.setattr(cb,'HOME',tmp_path/'mac')
    monkeypatch.setattr(cb,'BACKUPS',tmp_path/'usb')
    monkeypatch.setattr(cb,'connected',lambda:True)
    app=FastAPI()
    app.include_router(cb.router(lambda:'default'))
    with TestClient(app,client=('127.0.0.1',7)) as c:
        name=cb.snapshot()
        (cb.BACKUPS/name).write_bytes(b'bad zip')
        assert c.post('/api/creblock/recover/'+name,json={}).status_code==422
        assert not (cb.HOME/'Recovery').exists()
        assert c.get('/api/creblock').json()['items']==[]
        assert cb.snapshot(False)!=name
