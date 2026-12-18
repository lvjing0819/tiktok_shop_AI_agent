"""Search current M2 copy. Only reads local content blocks."""
import argparse
import json
from pathlib import Path
import sqlite3


def active(db):
    query = """SELECT id,title,data FROM blocks b WHERE kind='TXT' AND id LIKE 'M2-%'
        AND NOT EXISTS (SELECT 1 FROM versions v WHERE v.base=b.id AND v.child LIKE 'M2-%')"""
    for key, title, raw in db.execute(query):
        data = json.loads(raw)
        yield dict(id=key, source=data.get('来源'), level=data.get('层级'),
                   title=title, text=data.get('文案', ''), limit=data.get('使用限制'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('keyword')
    parser.add_argument('--db',type=Path,default=Path.home()/'Library/Application Support/CreBlock/blocks.sqlite3')
    args = parser.parse_args()
    with sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro', uri=True) as db:
        for row in active(db):
            if args.keyword.casefold() in (row['title']+' '+(row['text'] or '')).casefold():
                print(json.dumps(row,ensure_ascii=False))
