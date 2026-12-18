import json
from pathlib import Path

ROOT = Path('/Volumes/Elements/AI-video-agent-material')
LIB = ROOT/'CreBlock/03_AI-Video-Library'
SOURCE = ROOT/'shapewear/即梦'


def records():
    try:
        rows=json.loads((LIB/'index.json').read_text())
        if isinstance(rows,list) and all(isinstance(r,dict) and
                all(isinstance(r.get(k),str) for k in ('uid','path','title','tags','type','time','category')) for r in rows):
            return rows
    except (OSError,ValueError):
        pass
    return []


def resolve(row):
    original=row['type']=='AI原片'
    root=(SOURCE if original else LIB).resolve()
    path=(root/row['path']).resolve()
    suffix='.m4a' if row['type']=='AI原声' else '.mp4'
    if path.parent==root and path.name==row['path'] and path.suffix==suffix and path.is_file():
        return path
