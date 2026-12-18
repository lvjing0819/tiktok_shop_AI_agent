from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import creblock as cb, creblock_tags as tags

def test_tags(tmp_path,monkeypatch):
    monkeypatch.setattr(cb,'HOME',tmp_path/'mac')
    monkeypatch.setattr(cb,'BACKUPS',tmp_path/'disk')
    monkeypatch.setattr(cb,'connected',lambda:True)
    video=dict(uid='x',title='后脱设计',category='03_产品功能细节',path='03_产品功能细节/x.mp4')
    monkeypatch.setattr(tags.video_library,'catalog',lambda:(None,{'items':[video]}))
    app=FastAPI()
    app.include_router(cb.router(lambda:'default'))
    url='/api/creblock/tags'
    with TestClient(app,client=('127.0.0.1',1)) as c:
        text=c.post('/api/creblock',json=dict(title='文案',text='上厕所')).json()
        read=lambda:c.get(url).json()
        post=lambda **d:c.post(url,json=d)
        def find(name):return next(t['id'] for t in read()['tags'] if t['name']==name)
        x=find('后片开口')
        assert str(x) in read()['labels']['video:x']
        assert post(action='save',dim='生活场景',name='出差',aliases=['公干']).is_success
        y=find('出差')
        assert post(action='save',dim='生活场景',name='公干').status_code==409
        assert post(action='merge',tag=x,target=y).status_code==422
        for a in (text,'video:x'):
            assert post(action='assign',asset=a,tags=[y]).is_success
        z=find('通勤')
        assert post(action='merge',tag=y,target=z).is_success
        assert post(action='assign',asset=text,tags=[y]).status_code==409
        assert all(read()['labels'][a]=={str(z):'手动标注'} for a in (text,'video:x'))
        assert '公干' in next(t for t in read()['tags'] if t['id']==z)['aliases']
        assert post(action='star',asset='video:x').is_success
        assert read()['stars']==['video:x']
        assert cb.verify(cb.BACKUPS/cb.snapshot(),tmp_path/'restore')==1


def test_index_evidence_and_manual_override(tmp_path,monkeypatch):
    monkeypatch.setattr(cb,'HOME',tmp_path/'mac')
    def item(uid,title,words):
        return dict(uid=uid,title=title,category='03_产品功能细节',path='03_产品功能细节/x.mp4',
                    tags='卫生间取景 同结构限定 无 A 03_产品功能细节 '+words+' 1234567890123456789')
    rows=[item('1','展示后片','上厕所很方便'),item('2','冰箱取物','如厕麻烦'),
          item('3','面料特写','弹力很大'),item('4','展示后片','上厕所')]
    with cb.connection() as db:
        tags.schema(db)
        db.execute("insert into cb_assets(asset,manual) values('video:4',1)")
        for _ in range(2):
            tags.sync(db,rows)
            result=dict(db.execute("select asset,evidence from cb_labels join cb_tags on tag=id where name='上厕所'"))
            assert set(result)=={'video:1','video:2'}
            assert result['video:1'].startswith('画面候选')
            assert result['video:2'].startswith('口播关联')
