"""Shared CreBlock dictionary. Source media stay on the read-only drive."""
import json
import re
import sqlite3
from fastapi import HTTPException
from pydantic import BaseModel, Field
from . import video_library

SEED = {
 '目标人群':'美甲女性 上班族 通勤女性 产后女性 新娘 大码女性',
 '生活场景':'上厕所 久坐 通勤 日常办公 婚礼 约会 居家 试穿',
 '用户痛点':'肚子大 腰部赘肉 坐下堆肉 穿衣不平整 腰线不明显 腹部突出 自身痛点',
 '其他产品痛点':'肩带外露 勒肉 卷边 穿脱麻烦 难解扣 闷热 旧款问题',
 '产品细节':'底部暗扣 后片开口 可调节肩带 面料 加压结构 前排扣 细节展示',
 '产品功能':'收腹 提臀 塑腰 无痕 方便穿脱 防卷边 弹力',
 '素材来源':'达人实拍 自有实拍 AI生成 其他授权素材',
 '穿着过程':'穿入 调整 脱下 穿着示范',
 '效果展示':'正面效果 侧面效果 背面效果 试穿效果',
 '前后对比':'穿前穿后 竞品对比 对比展示',
 '情绪反应':'惊喜 吐槽 疑惑 满意 表情反应',
 '购买顾虑':'尺码 舒适度 透气性 顾虑回应',
 '悬念揭秘':'制造悬念 揭晓效果 悬念片段',
 '转场动作':'转身 遮挡 拉衣服 动作衔接',
 '成交引导':'指向购物车 促销提醒 购买引导'}
MEDIA_DIMS = {
    '袖型':'长袖 短袖 无袖',
    '肩带':'细肩带 宽肩带 抹胸',
    '裤型':'三角 四角 短腿 中腿',
    '胸部结构':'有胸垫 无胸垫 有钢圈 无钢圈',
    '穿脱结构':'后脱款 底扣 拉链',
    '实拍人脸':'有人脸 无人脸 可裁脸 人脸待核',
    '画面字幕':'中文字幕 英文字幕 西语字幕 无字幕 字幕待核',
    '复用范围':'同款限定 同结构限定 通用细节 痛点通用 范围待核',
    'AI内容':'正脸口播 穿着效果 动作 痛点 生活场景 AI原声 AI原片'}
SEED.update(MEDIA_DIMS)
ALIASES={'上厕所':'如厕 去洗手间','后片开口':'后脱设计 后脱式','方便穿脱':'穿脱方便','美甲女性':'长指甲女性','AI生成':'AI 生成'}
CATEGORIES='自身痛点 旧款问题 细节展示 穿着示范 试穿效果 对比展示 生活穿搭 表情反应 顾虑回应 悬念片段 动作衔接 购买引导'.split()
SEED['生活场景']+=' 生活穿搭'


def schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS cb_tags(id INTEGER PRIMARY KEY AUTOINCREMENT,dim TEXT NOT NULL,name TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS cb_terms(term TEXT PRIMARY KEY COLLATE NOCASE,tag INTEGER REFERENCES cb_tags(id));
    CREATE TABLE IF NOT EXISTS cb_assets(asset TEXT PRIMARY KEY,star INTEGER DEFAULT 0,manual INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS cb_labels(asset TEXT REFERENCES cb_assets(asset),tag INTEGER REFERENCES cb_tags(id),
        evidence TEXT NOT NULL,PRIMARY KEY(asset,tag));
    """)
    if not db.execute('SELECT 1 FROM cb_tags LIMIT 1').fetchone():
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM cb_tags LIMIT 1').fetchone():
            for dim,names in SEED.items():
                for name in names.split():
                    aliases=ALIASES.get(name,'').split() if name!='AI生成' else ['AI 生成']
                    save(db,dim,name,aliases,None)
        db.commit()


def save(db,dim,name,aliases,tag):
    name=name.strip()
    terms=[name]+[t.strip() for t in aliases if t.strip()]
    if dim not in SEED or any(not t or len(t)>48 for t in terms):
        raise HTTPException(422,'检查分类和标签长度')
    if tag is None:
        tag=db.execute('INSERT INTO cb_tags(dim,name) VALUES(?,?)',(dim,name)).lastrowid
    else:
        if not db.execute('UPDATE cb_tags SET name=? WHERE id=? AND dim=?',(name,tag,dim)).rowcount:
            raise HTTPException(409,'标签已变化，请刷新')
        db.execute('DELETE FROM cb_terms WHERE tag=?',(tag,))
    db.executemany('INSERT INTO cb_terms VALUES(?,?)',[(t,tag) for t in terms])


def sync(db, videos):
    known={x[0] for x in db.execute('SELECT asset FROM cb_assets')}
    terms=dict(db.execute('SELECT term,tag FROM cb_terms'))
    excluded={k for k,d in db.execute('SELECT id,dim FROM cb_tags') if d in MEDIA_DIMS}
    terms={t:k for t,k in terms.items() if k not in excluded}
    def index(asset,words,category=None):
        if asset in known:return
        db.execute('INSERT INTO cb_assets(asset) VALUES(?)',(asset,))
        found={v:'原文或标题命中' for k,v in terms.items() if k in words and not (k=='卷边' and '防卷边' in words)}
        if category in terms:found[terms[category]]='原目录'
        db.executemany('INSERT INTO cb_labels VALUES(?,?,?)',[(asset,k,v) for k,v in found.items()])
    for r in videos:
        n=r['category'][:2]
        index('video:'+r['uid'],r['title']+' '+r['path'].split('/')[-2],CATEGORIES[int(n)-1] if n.isdigit() and 1<=int(n)<=12 else None)
    for asset,title,data in db.execute("SELECT id,title,data FROM blocks WHERE kind IN ('TXT','AUDIO','GRP','AVATAR')"):
        index(asset,title+' '+json.loads(data).get('文案',''))

    enrich_index(db,videos)

class Change(BaseModel):
    action:str
    asset:str=''
    tags:list[int]=Field(default_factory=list,max_length=300)
    tag:int|None=None
    target:int|None=None
    dim:str=''
    name:str=''
    aliases:list[str]=Field(default_factory=list,max_length=80)


def routes(api,connection):
    @api.get('/tags')
    def read_tags():
        try: videos=video_library.catalog()[1]['items']
        except HTTPException: videos=[]
        with connection() as db:
            schema(db)
            db.execute('BEGIN IMMEDIATE')
            sync(db,videos)
            tags={k:dict(id=k,dim=d,name=n,aliases=[]) for k,d,n in db.execute('SELECT * FROM cb_tags ORDER BY id')}
            for term,k in db.execute('SELECT * FROM cb_terms'):
                if tags[k]['name']!=term:tags[k]['aliases'].append(term)
            labels={}
            for a,t,e in db.execute('SELECT * FROM cb_labels'):
                labels.setdefault(a,{})[t]=e
            stars=[a for a, in db.execute('SELECT asset FROM cb_assets WHERE star=1')]
            return dict(tags=list(tags.values()),labels=labels,stars=stars)

    @api.post('/tags')
    def update(c:Change):
        try:
            with connection() as db:
                schema(db)
                db.execute('BEGIN IMMEDIATE')
                if c.action=='save':
                    save(db,c.dim,c.name,c.aliases,c.tag)
                elif c.action=='merge':
                    dims=db.execute('SELECT dim FROM cb_tags WHERE id IN (?,?)',(c.tag,c.target)).fetchall()
                    if len(dims)!=2 or dims[0]!=dims[1]:raise HTTPException(422,'只能合并同类的两个标签')
                    db.execute('UPDATE cb_terms SET tag=? WHERE tag=?',(c.target,c.tag))
                    db.execute('INSERT OR IGNORE INTO cb_labels SELECT asset,?,evidence FROM cb_labels WHERE tag=?',(c.target,c.tag))
                    db.execute('DELETE FROM cb_labels WHERE tag=?',(c.tag,))
                    db.execute('DELETE FROM cb_tags WHERE id=?',(c.tag,))
                elif c.action=='assign':
                    if not db.execute('UPDATE cb_assets SET manual=1 WHERE asset=?',(c.asset,)).rowcount:
                        raise HTTPException(404,'未找到素材')
                    previous=dict(db.execute('SELECT tag,evidence FROM cb_labels WHERE asset=?',(c.asset,)))
                    db.execute('DELETE FROM cb_labels WHERE asset=?',(c.asset,))
                    db.executemany('INSERT INTO cb_labels VALUES(?,?,?)',[(c.asset,k,previous[k] if '候选' in previous.get(k,'') else '手动标注') for k in set(c.tags)])
                elif c.action=='star' and c.asset.startswith('video:'):
                    if not db.execute('UPDATE cb_assets SET star=1-star WHERE asset=?',(c.asset,)).rowcount:
                        raise HTTPException(404,'未找到素材')
                else:raise HTTPException(422,'无效操作')
            return True
        except sqlite3.IntegrityError:
            raise HTTPException(409,'名称或同义词重复，或标签已变化，请刷新')


def enrich_index(db, videos):
    """One-time additive migration per asset. Never overwrite manual selections."""
    db.execute('CREATE TABLE IF NOT EXISTS cb_index_v2(asset TEXT PRIMARY KEY REFERENCES cb_assets(asset))')
    pending={a for a, in db.execute('SELECT asset FROM cb_assets WHERE manual=0 AND asset NOT IN (SELECT asset FROM cb_index_v2)')}
    terms=dict(db.execute('SELECT term,tag FROM cb_terms'))
    excluded={k for k,d in db.execute('SELECT id,dim FROM cb_tags') if d in MEDIA_DIMS}
    terms={t:k for t,k in terms.items() if k not in excluded}
    for name, aliases in [('上厕所',['去厕所','小便']),('后片开口',['后脱','后片开口设计'])]:
        if name in terms:
            for alias in aliases:
                terms.setdefault(alias,terms[name])
    for row in videos:
        asset='video:'+row['uid']
        if asset not in pending:continue
        title=row['title']
        raw=row.get('tags') or ''
        parts=re.split(r'\s[ABCＳS]\s+\S+\s+',raw,maxsplit=1)
        # The preamble describes the entire source, not this shot.
        speech=parts[1] if len(parts)==2 else ''
        legacy=raw if not speech and not re.search(r'\d{15,}',raw) else ''
        note=row.get('note','')
        evidence={}
        for field,text in [('场景参考 · 索引备注',note),('场景参考 · 原标签',legacy),
                           ('口播关联 · 索引转写',speech),('画面候选 · 镜头标题',title)]:
            if not text:continue
            for term,k in terms.items():
                if term not in text:continue
                if term=='卷边' and not re.search(r'(?<![防不])卷边',text):continue
                if term in ('后脱','后脱式','后脱设计') and field.startswith('口播'):
                    evidence[k]='口播关联 · 后脱结构待核'
                else:evidence[k]=field
        scene=terms.get('上厕所')
        if scene and '卫生间' in raw and ('衣服不脱就上完了' in speech or ('提回' in title and '后脱' in raw)):
            evidence[scene]='场景参考 · 卫生间穿脱情境'
        if scene and scene in evidence:
            if re.search('拉开后片|展示后片|后片翻开|拉后片|反手下拉|展示裆片|底裆挂钩|手持开扣|指向底扣|提回|手拉侧边|内层开口',title):
                evidence[scene]='画面候选 · 操作标题与如厕语境'
            elif '解释如厕' in title:
                evidence[scene]='口播关联 · 标题说明'
        db.executemany("""INSERT INTO cb_labels VALUES(?,?,?) ON CONFLICT(asset,tag)
            DO UPDATE SET evidence=excluded.evidence WHERE cb_labels.evidence='原文或标题命中'""",
            [(asset,k,v) for k,v in evidence.items()])
        db.execute('INSERT INTO cb_index_v2 VALUES(?)',(asset,))
