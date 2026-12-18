import pytest
from app import creblock as cb
from app.creblock_copy import compile_copy, ingest, schema


def sample():
    src = dict(source='v.mp4',sha256='abc',duration=3,plan='顺序',caution='口述',title='测试',
               shots=[dict(id='S001',start=0,end=1,action='镜头一',path='a'),
                      dict(id='S002',start=1,end=3,action='镜头二',path='b')],
               lines=[dict(id='L001',start=0,end=3,text='原句',primary='痛点',tone='疑问',
                           basis='转写',raw='原句',subtitle=[])])
    plan = dict(sha256='abc',language='中文',review='待复核',style='问答',
                edits={'L001':[[1.5,'第一句'],[3,'第二句']]},intents={},tones={},
                tags={'L001b':'上厕所'},sections=[['L001b','解释','场景','','','建议','公式','']])
    return src,plan


def test_copy_layers_and_replay(tmp_path,monkeypatch):
    monkeypatch.setattr(cb,'HOME',tmp_path)
    blocks = compile_copy(*sample())
    with cb.connection() as db:
        schema(db)
        assert ingest(db,blocks)==5 and ingest(db,blocks)==0
        key='M2-abc-A'
        for level in ['完整文案','文案结构','营销段落','单句话术']:
            _,data,parts,_=blocks[key]
            assert data['层级']==level and data['状态']=='待复核'
            key=parts[0]
        assert parts==['REAL-v-S001','REAL-v-S002']
        assert blocks['M2-abc-L001b'][2]==['REAL-v-S002']
        assert db.execute('SELECT count(*) FROM cb_labels').fetchone()==(4,)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_copy_reject_mismatch_and_partial():
    for bad in [dict(sha256='wrong'),dict(sections=[]),dict(edits={'L001':[[4,'越界']]}),
                dict(tags={'L002':'久坐'})]:
        src,plan=sample()
        with pytest.raises(ValueError):
            compile_copy(src,plan|bad)
