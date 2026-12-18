"""Export current evidence identifiers or commit independently reviewed profiles."""
import argparse
import json
from pathlib import Path
from dotenv import load_dotenv
from app import creblock_analysis as analysis, creblock_products as mx, creblock as cb


def main():
    load_dotenv('.env')
    parser=argparse.ArgumentParser()
    parser.add_argument('--shop')
    parser.add_argument('--apply',type=Path)
    args=parser.parse_args()
    shops=mx.shops()
    shop=args.shop or (next(iter(shops)) if len(shops)==1 else None)
    if shop not in shops:
        parser.error('请用 --shop 指定已授权的墨西哥店铺')
    if not args.apply:
        for p in mx.read(shop)['products']:
            print(json.dumps(dict(id=p['id'],fingerprint=analysis.fingerprint(p),
                  title=p['title'],main=p['main'],detail=p['detail'],status=p['status'],
                  description=p['description'],attributes=p['attributes'],
                  seller=[s['seller'] for s in p['skus']]),ensure_ascii=False))
        return
    items=json.loads(args.apply.read_text(encoding='utf-8'))
    if not isinstance(items,list) or not items:
        parser.error('需要非空的分析记录数组')
    def checkpoint():
        name=cb.snapshot()
        cb.drill(name)
        print('恢复校验通过',name)
    checkpoint()
    with cb.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        print('分析数',analysis.apply(db,shop,items))
    checkpoint()


if __name__=='__main__':
    main()
