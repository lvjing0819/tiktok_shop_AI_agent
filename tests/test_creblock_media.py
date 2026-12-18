import sqlite3
from app import creblock_media as media, creblock_tags as tags
from scripts.creblock_media_tags import infer, apply


def test_unknown_is_not_safe():
    row=dict(uid='v',title='手拉面料',category='03_产品功能细节',tags='灰色短袖配束腰 同款限定')
    found=infer(row,(0,''))
    assert {'人脸待核','字幕待核','同款限定'} <= found.keys()
    assert '无人脸' not in found and '无字幕' not in found
    assert '候选' in found['短袖']
    assert '中文字幕' in infer(row,(1,'塑身衣'))


def test_preserve():
    db=sqlite3.connect(':memory:')
    tags.schema(db)
    row=dict(uid='v',title='底扣',category='02_其他产品痛点')
    apply(db,[row],{})
    before=db.execute('SELECT count(*) FROM cb_labels').fetchone()
    apply(db,[row],{})
    assert db.execute('SELECT count(*) FROM cb_labels').fetchone()==before
    db.execute('UPDATE cb_assets SET manual=1')
    db.execute('DELETE FROM cb_labels')
    apply(db,[row],{})
    assert not db.execute('SELECT * FROM cb_labels').fetchone()


def test_media_boundary(tmp_path,monkeypatch):
    monkeypatch.setattr(media,'LIB',tmp_path/'library')
    media.LIB.mkdir()
    (tmp_path/'outside.mp4').touch()
    (media.LIB/'clip.mp4').touch()
    (media.LIB/'link.mp4').symlink_to(tmp_path/'outside.mp4')
    for bad in ['../outside.mp4','link.mp4','index.json']:
        assert media.resolve(dict(path=bad,type='AI片段')) is None
    assert media.resolve(dict(path='clip.mp4',type='AI片段'))==media.LIB/'clip.mp4'


def test_scope_and_counterexample():
    given=dict(uid='v',title='手持底扣',category='02_其他产品痛点',tags='黑色连体衣 同款限定')
    assert '同款限定' in infer(given)
    assert '痛点通用' not in infer(given)
    given['uid']='7416606784875449652_S067'
    assert {'底扣','中文字幕','范围待核'} <= infer(given).keys()
    assert '痛点通用' not in infer(given)
