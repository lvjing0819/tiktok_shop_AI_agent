import argparse
import itertools
import json
from pathlib import Path
import re


def words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def audit(rows, count, wpm):
    if wpm<=0 or not rows or len(rows)!=count:
        raise ValueError('检查条数和语速')
    texts, hooks, angles, lengths = {},set(),set(),{}
    for row in rows:
        key=row['id']
        if key in texts or not row['lines'] or not row['angle'].strip() or row['angle'] in angles:
            raise ValueError(f'{key} 方向或编号重复，或内容为空')
        angles.add(row['angle'])
        for line in row['lines']:
            if any(not str(line.get(k) or '').strip() for k in ('intent','es','zh','tone','visual','asset')):
                raise ValueError(f'{key} 有空字段')
            if re.search(r'[一-鿿]|\[|\]',line['es']):
                raise ValueError(f'{key} 检查纯口播')
        hook=tuple(words(row['lines'][0]['es']))
        tokens=words(' '.join(line['es'] for line in row['lines']))
        if not hook or hook in hooks or len(tokens)<3:
            raise ValueError(f'{key} 开头重复或过短')
        hooks.add(hook)
        lengths[key]={'words':len(tokens),'seconds':round(60*len(tokens)/wpm,1)}
        texts[key]=set(zip(tokens,tokens[1:],tokens[2:]))
    pairs=[]
    for a,b in itertools.combinations(texts,2):
        x,y=texts[a],texts[b]
        if x==y:
            raise ValueError(f'{a} 与 {b} 文案重复')
        pairs.append([a,b,round(100*len(x&y)/len(x|y),2)])
    return dict(wpm=wpm,lengths=lengths,pairs=sorted(pairs,key=lambda p:-p[2]))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('file',type=Path)
    parser.add_argument('--count',type=int,required=True)
    parser.add_argument('--wpm',type=float,default=155)
    args=parser.parse_args()
    print(json.dumps(audit(json.loads(args.file.read_text(encoding='utf8')),args.count,args.wpm),ensure_ascii=False,indent=2))
