"""Apply P0 tags after validating a recovery copy. Never replace manual labels."""
import json
import re
import sys
from pathlib import Path
from app import creblock as cb, creblock_tags as tags, creblock_media as media, video_library

KNOWN = {
    '7574717024238016612_S036':'长袖 短腿 后脱款 可裁脸 中文字幕 同款限定',
    '7416606784875449652_S067':'底扣 中文字幕 范围待核',
    '7677879151839877051_legacy_8':'可裁脸',
}
RULES = {
    '长袖':'长袖', '短袖':'短袖', '无袖':'无袖|吊带', '细肩带':'细肩带|细带连体',
    '宽肩带':'宽肩带|宽带连体', '抹胸':'抹胸','三角':'三角','四角':'四角',
    '短腿':'短腿','中腿':'中腿|中长腿','有胸垫':'自带胸垫|带胸垫',
    '无胸垫':'无胸垫','有钢圈':'有钢圈','无钢圈':'无钢圈',
    '后脱款':'后脱|拉开后片','底扣':'底扣|裆扣|底部暗扣','拉链':'拉链'
}


def infer(row, scan=None):
    if row['uid'].startswith('ai-'):
        found={'AI生成':'即梦原片', row['tags'] or row['type']:'抽帧候选 · 即梦' if row['tags'] else '即梦原片'}
        matches={
            '后脱展示':'后脱款 后片开口 方便穿脱',
            '长指甲解扣':'美甲女性 底扣',
            '腰腹弹力':'弹力',
            '长袖手臂':'长袖',
            '长袖短腿腰腹':'长袖 短腿 正面效果',
            '长袖短腿背面':'长袖 短腿 背面效果',
            '长袖短腿侧后腰':'长袖 短腿 侧面效果',
            
            '掀衣露腰':'拉衣服',
        }
        found.update(dict.fromkeys(matches.get(row['title'],'').split(),'抽帧候选 · 即梦'))
        return found
    title=row['title']
    raw=row.get('tags','')
    labels={}
    for name,pattern in RULES.items():
        if re.search(pattern,title):
            labels[name]='画面候选 · 标题'
        elif re.search(pattern,raw.split(' ')[0]) and not re.search('外套|外搭|上衣|多款|两款',raw.split(' ')[0]):
            labels[name]='款式候选 · 整片描述'
    scope=next((s for s in ['同款限定','同结构限定'] if s in raw.split()),None)
    if not scope and row['category'][:2] in ('01','02'):
        scope='痛点通用'
    elif not scope and re.search('面料|拉伸|走线',title):
        scope='通用细节'
    if scope:
        labels[scope]='复用候选 · 原分类'
    if scan:
        faces,text=scan
        if faces:
            labels['有人脸']='抽帧候选 · 人脸检测'
        if re.search('[一-鿿]{2}',text):
            labels['中文字幕']='字幕候选 · 逐句关联或抽帧'
        if re.search(r'\b(the|your|with|this|you|bodyshaper)\b',text,re.I):
            labels['英文字幕']='字幕候选 · 逐句关联或抽帧'
        if re.search(r'\b(para|como|faja|talla|cintura)\b',text,re.I):
            labels['西语字幕']='字幕候选 · 逐句关联或抽帧'
    for name in KNOWN.get(row['uid'],'').split():
        for names in tags.MEDIA_DIMS.values():
            if name in names.split():
                for old in names.split():
                    labels.pop(old,None)
        labels[name]='样片复核 · 使用前核对裁切'
    for dim,unknown in [('实拍人脸','人脸待核'),('画面字幕','字幕待核'),('复用范围','范围待核')]:
        if not labels.keys() & set(tags.MEDIA_DIMS[dim].split()):
            labels[unknown]='待复核'
    return labels


def apply(db,rows,scans):
    terms=dict(db.execute('SELECT term,tag FROM cb_terms'))
    for dim,names in tags.MEDIA_DIMS.items():
        for name in names.split():
            if name not in terms:
                tags.save(db,dim,name,[],None)
    terms=dict(db.execute('SELECT term,tag FROM cb_terms'))
    manual={a for a, in db.execute('SELECT asset FROM cb_assets WHERE manual=1')}
    for row in rows:
        uid=row['uid']
        asset='video:'+uid
        if asset in manual:
            continue
        db.execute('INSERT OR IGNORE INTO cb_assets(asset) VALUES(?)',(asset,))
        db.execute("DELETE FROM cb_labels WHERE asset=? AND evidence LIKE 'P0 · %'",(asset,))
        db.executemany('INSERT OR IGNORE INTO cb_labels VALUES(?,?,?)',
                       [(asset,terms[k],'P0 · '+v) for k,v in infer(row,scans.get(uid)).items() if k in terms])


if __name__=='__main__':
    scans={}
    for line in Path(sys.argv[1]).read_text().splitlines():
        uid,n,words=line.split('\t',2)
        scans[uid]=(int(n),words)
    root,catalog=video_library.catalog()
    for file in (root/'拆解记录').glob('*/timeline.json'):
        source=json.loads(file.read_text())
        for line in source.get('lines',[]):
            if not line.get('subtitle'):
                continue
            for shot in line['shots']:
                uid=source['source_id']+'_'+shot
                n,text=scans.get(uid,(0,''))
                scans[uid]=(n,text+' '+' '.join(line['subtitle']))
    rows=catalog['items']+media.records()
    def checkpoint():
        name=cb.snapshot()
        print(name,cb.drill(name)['count'])
    checkpoint()
    with cb.connection() as db:
        tags.schema(db)
        db.execute('BEGIN IMMEDIATE')
        apply(db,rows,scans)
        print(db.execute("SELECT name,count(*) FROM cb_labels JOIN cb_tags ON tag=id WHERE evidence LIKE 'P0 · %' GROUP BY name").fetchall())
    checkpoint()
