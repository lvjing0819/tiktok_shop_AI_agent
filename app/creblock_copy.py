"""Import one reviewed outline at a time. Never promote an import to approved."""
import argparse
import hashlib
import json
from pathlib import Path

from . import creblock as cb
from .creblock_tags import schema


def compile_copy(src, plan):
    sha = src['sha256']
    if plan['sha256'] != sha:
        raise ValueError('原片与复核记录不符')
    prefix = 'M2-' + sha + '-'
    source = Path(src['source'])
    common = {'来源':source.name,'哈希':sha,'状态':'待复核','语言':plan['language'],
              '原片路径':str(source),'使用限制':src['caution'],'复核记录':plan['review']}
    output = {}
    shots = src['shots']
    parts = []
    lines = []
    gaps = []
    prev = 0
    for row in src['lines']:
        code = row['id']
        start, end = row['start'], row['end']
        if not 0 <= prev <= start < end <= src['duration'] + .01:
            raise ValueError(code)
        if start-prev > .05:
            gaps.append(f'{prev:.2f}–{start:.2f} 未对齐')
        prev = end
        edits = plan['edits'].get(code, [[end, row['text']]])
        if edits[-1][0] != end:
            raise ValueError(code)
        for i,(stop,text) in enumerate(edits):
            if not start < stop <= end or not text.strip():
                raise ValueError(code)
            if text == '〔仅记录画面〕':
                gaps.append(f'{start:.2f}–{stop:.2f} 无收录口播')
            else:
                lines.append((code + (chr(97+i) if len(edits)>1 else ''),row,start,stop,text))
            start = stop
    if src['duration']-prev > .05:
        gaps.append(f"{prev:.2f}–{src['duration']:.2f} 未对齐")
    if set(plan['edits'])-{row['id'] for row in src['lines']}:
        raise ValueError('修订句号不存在')
    for name in ('intents','tones','tags'):
        if plan[name].keys()-{x[0] for x in lines}:
            raise ValueError(name+' 引用了不存在的句子')
    if not lines or len(set(x[0] for x in lines)) != len(lines):
        raise ValueError('缺句或重号')

    def emit(key,level,title,body,start,end,info,children,tags):
        if key in output:
            raise ValueError(key)
        data = {**common,'层级':level,'文案':body,'时间':f'{start:.2f}–{end:.2f} 秒',**info}
        output[key] = (title,data,children,set(tags))
        return key

    cursor = 0
    for idx,section in enumerate(plan['sections'],1):
        last,role,scene,problem,solution,reuse,formula,labels = section
        chunk = []
        while cursor<len(lines):
            line = lines[cursor]
            cursor += 1
            chunk.append(line)
            if line[0]==last:
                break
        if not chunk or chunk[-1][0]!=last:
            raise ValueError(last)
        context = {'营销意图':role,'场景':scene,'痛点':problem,'解决方案':solution,
                   '复用建议':reuse,'改写公式':formula}
        children = []
        media = {}
        for j,(code,row,start,end,text) in enumerate(chunk):
            ids = []
            for shot in shots:
                if min(end,shot['end'])<=max(start,shot['start']):
                    continue
                sid = shot['id']
                key = 'REAL-'+source.stem+'-'+sid
                if key not in output:
                    emit(key,'同期镜头',shot['action'], '',shot['start'],shot['end'],
                         {'路径':shot['path']},[],[])
                ids.append(key)
                media[sid] = shot['action']
            intent = plan['intents'].get(code,row['primary'])
            tags = plan['tags'].get(code, '').split()
            info = {**context,'话术':intent,'营销意图':intent+' · '+role,
                    '段内位置':f'{j+1}/{len(chunk)}','语气':plan['tones'].get(code,row['tone']),
                    '依据':'原声分段听校，边界待核 · 旧记录为'+row['basis'],
                    '次要作用':row.get('secondary','') if row['primary']!='画面动作' else '',
                    '原记录':row['text'],'后接':'可在段末收束' if j+1==len(chunk) else chunk[j+1][-1],'原转写':row['raw'],
                    '画面文字':' / '.join(row['subtitle']),'句号':code,
                    '对应镜头':' '.join(k.split('-')[-1] for k in ids),
                    '推荐画面':' → '.join(output[k][0] for k in ids),
                    '接续':'可从此句进入本段' if j==0 else '前接「'+chunk[j-1][-1]+'」',
                    '口型':'改词优先用动作镜头覆盖，露脸同期需核口型'}
            children.append(emit(prefix+code,'单句话术',text,text,start,end,info,ids,tags))
        tags = set(labels.split()).union(*(output[k][3] for k in children))
        parts.append(emit(prefix+f'P{idx:03}','营销段落',role,'\n'.join(x[-1] for x in chunk),
                          chunk[0][2],chunk[-1][3],{**context,'对应镜头':' '.join(media),
                          '推荐画面':' → '.join(media.values())},children,tags))
    if cursor!=len(lines):
        raise ValueError('末段漏句')
    tags = set().union(*(output[k][3] for k in parts))
    outline = ' → '.join(output[k][0] for k in parts)
    info = {'营销意图':plan['style'],'复用建议':src['plan'],'时间缺口':' / '.join(gaps)}
    structure = emit(prefix+'B','文案结构',src['title'],outline,0,src['duration'],info,parts,tags)
    emit(prefix+'A','完整文案',src['title'],'\n'.join(x[-1] for x in lines),0,src['duration'],
         {**info,'结构':outline},[structure],tags)
    return output


def ingest(db, blocks):
    terms = dict(db.execute('SELECT term,tag FROM cb_terms'))
    added = 0
    for key,(title,data,parts,tags) in blocks.items():
        real = data['层级']=='同期镜头'
        old = db.execute('SELECT title,data FROM blocks WHERE id=?',(key,)).fetchone()
        if old:
            prior = json.loads(old[1])
            if real:
                if (prior.get('哈希'),prior.get('路径'))!=(data['哈希'],data['路径']):
                    raise ValueError(key)
            elif old[0]!=title or prior!=data or parts!=[r[0] for r in db.execute(
                    'SELECT child FROM parts WHERE parent=? ORDER BY pos',(key,))]:
                raise ValueError('已入库，请另起修订版 '+key)
            continue
        cb.add(db,'REAL' if real else 'TXT',title,data,parts,key)
        if real:
            continue
        added += 1
        db.execute('INSERT INTO cb_assets(asset) VALUES(?)',(key,))
        if data.get('句号'):
            base = 'TXT-'+Path(data['来源']).stem+'-'+data['句号'].rstrip('abcdefghijklmnopqrstuvwxyz')
            if db.execute('SELECT 1 FROM blocks WHERE id=?',(base,)).fetchone():
                db.execute('INSERT INTO versions VALUES(?,?)',(key,base))
                db.execute('UPDATE blocks SET star=(SELECT star FROM blocks WHERE id=?) WHERE id=?',(base,key))
                if db.execute('SELECT manual FROM cb_assets WHERE asset=?',(base,)).fetchone()==(1,):
                    db.execute('INSERT INTO cb_labels SELECT ?,tag,evidence FROM cb_labels WHERE asset=?',(key,base))
                    db.execute('UPDATE cb_assets SET manual=1 WHERE asset=?',(key,))
                    continue
        for tag in tags:
            db.execute('INSERT OR IGNORE INTO cb_labels VALUES(?,?,?)',(key,terms[tag],'听校草稿 · '+data['层级']))
    return added


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('timeline',type=Path)
    parser.add_argument('plan',type=Path)
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    src,plan = [json.loads(p.read_text()) for p in (args.timeline,args.plan)]
    with open(src['source'],'rb') as f:
        if hashlib.file_digest(f,'sha256').hexdigest()!=src['sha256']:
            raise ValueError('原片指纹不符')
    blocks = compile_copy(src,plan)
    for _,data,_,_ in blocks.values():
        if '路径' in data and not (cb.DRIVE.parent/'shapewear-video-database'/data['路径']).is_file():
            raise FileNotFoundError(data['路径'])
    if args.apply:
        print('before',cb.snapshot())
    with cb.connection() as db:
        schema(db)
        db.execute('BEGIN IMMEDIATE')
        print('copy additions',ingest(db,blocks))
        if ingest(db,blocks) or db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('关联检查失败')
        if not args.apply:
            db.rollback()
    if args.apply:
        print('after',cb.snapshot())


if __name__=='__main__':
    main()
