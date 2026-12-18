"""Local, immutable content blocks. Never write to the media catalog."""
import asyncio
import re
import shutil
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home() / 'Library/Application Support/CreBlock'
VOLUME = Path('/Volumes/Elements')
DRIVE = VOLUME / 'AI-video-agent-material/CreBlock'
BACKUPS = DRIVE / '08_Backups/Database'
LOCK = threading.Lock()


@contextmanager
def connection():
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(HOME/'blocks.sqlite3', timeout=8)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript('''
        CREATE TABLE IF NOT EXISTS blocks(
          id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,
          data TEXT NOT NULL, star INTEGER DEFAULT 0, created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS versions(
          child TEXT PRIMARY KEY REFERENCES blocks(id), base TEXT REFERENCES blocks(id));
        CREATE TABLE IF NOT EXISTS parts(
          parent TEXT REFERENCES blocks(id), pos INTEGER, child TEXT REFERENCES blocks(id),
          PRIMARY KEY(parent,pos));
        CREATE TABLE IF NOT EXISTS placements(
          parent TEXT, pos INTEGER, track TEXT NOT NULL, offset_ms INTEGER NOT NULL,
          start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, muted INTEGER NOT NULL,
          PRIMARY KEY(parent,pos), FOREIGN KEY(parent,pos) REFERENCES parts(parent,pos));
        ''')
        yield db


def connected():
    return VOLUME.is_mount() and BACKUPS.resolve() == BACKUPS


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(file, destination):
    with zipfile.ZipFile(file) as z:
        manifest = json.loads(z.read('manifest.json'))
        if set(z.namelist()) != set(manifest) | {'manifest.json'}:
            raise ValueError('清单异常')
        if 'blocks.sqlite3' not in manifest:
            raise ValueError('缺少数据库校验值')
        for name, checksum in manifest.items():
            if digest(z.read(name)) != checksum:
                raise ValueError('校验失败')
        with destination.open('xb') as out:
            out.write(z.read('blocks.sqlite3'))
    with closing(sqlite3.connect(destination)) as db:
        if not {'blocks','parts'} <= {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
            raise ValueError('缺少积木表')
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('恢复库异常')
        return db.execute('SELECT count(*) FROM blocks').fetchone()[0]


def snapshot(force=True):
    with LOCK:
        if not connected():
            raise HTTPException(503, '请连接 Elements，数据仍保存在本机')
        BACKUPS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with connection() as db, closing(sqlite3.connect(tmp/'blocks.sqlite3')) as target:
                db.backup(target)
            files = {'blocks.sqlite3': (tmp/'blocks.sqlite3').read_bytes()}
            for pattern in ['app/*.py','frontend/src/*','frontend/package*.json','frontend/tsconfig*.json',
                            'frontend/vite.config.*','frontend/*.html','requirements*.txt','skills/**/SKILL.md','scripts/creblock_analyze.py','docs/creblock*']:
                for p in ROOT.glob(pattern):
                    if p.is_file() and not p.is_symlink():
                        files['source/'+str(p.relative_to(ROOT))] = p.read_bytes()
            manifest = {k:digest(v) for k,v in files.items()}
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            previous = max(BACKUPS.glob('cb-*.zip'), default=None)
            if previous and not force and stamp[:8] == previous.name[3:11]:
                try:
                    with zipfile.ZipFile(previous) as z:
                        if json.loads(z.read('manifest.json')) == manifest and z.testzip() is None:
                            return previous.name
                except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                    pass
            file = BACKUPS / ('cb-'+stamp+'.partial')
            with zipfile.ZipFile(file, 'x', zipfile.ZIP_DEFLATED) as z:
                for name, data in files.items():
                    z.writestr(name, data)
                z.writestr('manifest.json', json.dumps(manifest))
            verify(file, tmp/'restored.sqlite3')
            saved = file.with_suffix('.zip')
            file.rename(saved)
            return saved.name


PATTERN = re.compile(r'cb-([0-9]{8}-[0-9]{6}-[0-9]{6})[.]zip')


def history():
    return sorted((p.name for p in BACKUPS.glob('cb-*.zip')
                   if PATTERN.fullmatch(p.name) and p.is_file() and not p.is_symlink()), reverse=True) if connected() else []


def retention(names, now):
    keep = set(names[:2])
    weeks, months = set(), set()
    for name in names:
        try:
            dt = datetime.strptime(name[3:-4], '%Y%m%d-%H%M%S-%f')
        except ValueError:
            continue
        week, month = dt.isocalendar()[:2], (dt.year,dt.month)
        if (dt >= now-timedelta(days=7) or
            (week not in weeks and len(weeks)<4) or (month not in months and len(months)<6)):
            keep.add(name)
        weeks.add(week)
        months.add(month)
    return keep


def drill(name, export=False):
    if name not in history():
        raise HTTPException(404,'恢复点不可用')
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'copy.sqlite3'
        count = verify(BACKUPS/name,path)
        if export:
            dest = HOME/'Recovery'/uuid4().hex
            dest.mkdir(parents=True,mode=0o700)
            shutil.copyfile(path,dest/path.name)
            if digest(path.read_bytes()) != digest((dest/path.name).read_bytes()):
                raise ValueError('恢复副本校验失败')
            return {'count':count,'path':str(dest/path.name)}
        return {'count':count}


def health():
    try:
        return json.loads((HOME/'health.json').read_text())
    except (OSError,ValueError):
        return {}


def tick():
    HOME.mkdir(mode=0o700,parents=True,exist_ok=True)
    now = datetime.now()
    state = health()
    try:
        latest = snapshot(False)
        state.update(last=now.isoformat(timespec='seconds'),error='')
        if state.get('week') != now.strftime('%G-%V'):
            for name in history():
                drill(name)
            state['week'] = now.strftime('%G-%V')
        if state.get('month') != now.strftime('%Y-%m'):
            state['count'] = drill(latest)['count']
            state['month'] = now.strftime('%Y-%m')
        names = history()
        for name in set(names)-retention(names,now):
            archive = BACKUPS/'Archive'
            archive.mkdir(exist_ok=True)
            if not (archive/name).exists() and archive.resolve()==archive:
                (BACKUPS/name).rename(archive/name)
    except Exception as exc:
        state['error'] = str(exc)
        logging.warning('CreBlock backup: %s',exc)
    tmp = HOME/(uuid4().hex+'.tmp')
    tmp.write_text(json.dumps(state))
    tmp.replace(HOME/'health.json')


async def worker():
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception:
            logging.exception('CreBlock backup failed')
        await asyncio.sleep(900)


def add(db, kind, title, data, parts=(), key=None):
    key = key or kind+'-'+uuid4().hex
    db.execute('INSERT INTO blocks(id,kind,title,data) VALUES(?,?,?,?)',
               (key,kind,title,json.dumps(data,ensure_ascii=False)))
    db.executemany('INSERT INTO parts VALUES(?,?,?)',[(key,i,v) for i,v in enumerate(parts)])
    return key


class Placement(BaseModel):
    """Source times are relative to the selected block, not the original file."""
    block: str
    track: Literal['video', 'audio', 'copy']
    offset_ms: int = Field(ge=0, le=86400000, strict=True)
    start_ms: int = Field(ge=0, le=86400000, strict=True)
    end_ms: int = Field(gt=0, le=86400000, strict=True)
    muted: bool = False


def save_timeline(db, title, text, timeline):
    allowed = {'video': {'REAL', 'VIDEO'}, 'audio': {'AUDIO', 'REAL', 'VIDEO'}, 'copy': {'TXT'}}
    for clip in timeline:
        row = db.execute('SELECT kind,data FROM blocks WHERE id=?', (clip.block,)).fetchone()
        if not row or row[0] not in allowed[clip.track]:
            raise HTTPException(422, '积木不存在或轨道类型不匹配')
        data = json.loads(row[1])
        duration = data.get('duration_ms')
        if duration is None and row[0] == 'REAL':
            span = re.fullmatch(r'(\d+(?:\.\d+)?)–(\d+(?:\.\d+)?) 秒', data.get('时间', ''))
            if span:
                duration = round((float(span[2]) - float(span[1])) * 1000)
        if clip.end_ms <= clip.start_ms or (duration is not None and clip.end_ms > duration):
            raise HTTPException(422, '截取区间无效或超过素材时长')
    key = add(db, 'GRP', title, {'文案': text}, [clip.block for clip in timeline])
    db.executemany('INSERT INTO placements VALUES(?,?,?,?,?,?,?)', [
        (key, i, c.track, c.offset_ms, c.start_ms, c.end_ms, c.muted)
        for i, c in enumerate(timeline)])
    return key


class Draft(BaseModel):
    timeline: list[Placement] = Field(default_factory=list, max_length=200)
    base: str | None = None
    title: str = Field(min_length=1,max_length=160)
    text: str = Field(default='',max_length=12000)
    parts: list[str] = Field(default_factory=list,max_length=200)


def router(scope):
    def local(request: Request, shop=Depends(scope)):
        if not request.client or request.client.host not in ('127.0.0.1','::1') or shop!='default':
            raise HTTPException(403,'仅限本机默认工作区')
        if request.method!='GET' and request.headers.get('content-type','').split(';')[0]!='application/json':
            raise HTTPException(415)
    api=APIRouter(prefix='/api/creblock',dependencies=[Depends(local)])

    @api.get('')
    def read():
        with connection() as db:
            items={k:dict(id=k,kind=t,title=n,data=json.loads(d),star=bool(f),parts=[])
                   for k,t,n,d,f in db.execute('SELECT id,kind,title,data,star FROM blocks ORDER BY rowid DESC')}
            for parent,child in db.execute('SELECT parent,child FROM parts ORDER BY pos'):
                items[parent]['parts'].append(child)
            for parent,pos,track,offset,start,end,muted in db.execute(
                    'SELECT parent,pos,track,offset_ms,start_ms,end_ms,muted FROM placements ORDER BY parent,pos'):
                item = items[parent]
                item.setdefault('timeline', []).append(dict(
                    block=item['parts'][pos], track=track, offset_ms=offset,
                    start_ms=start, end_ms=end, muted=bool(muted)))
                item['duration_ms'] = max(item.get('duration_ms', 0), offset + end - start)
            for child,base in db.execute('SELECT child,base FROM versions'):
                items[child]['base']=base
        online=connected()
        return dict(items=list(items.values()),online=online,history=history(),health=health(),
                    latest=max((p.name for p in BACKUPS.glob('cb-*.zip')),default=None) if online else None)

    @api.post('')
    def create(draft:Draft):
        if draft.timeline and draft.parts:
            raise HTTPException(422, '时间轴与旧版顺序列表不能同时提交')
        if not draft.title.strip() or not (draft.text.strip() or draft.parts or draft.timeline):
            raise HTTPException(422,'请填写标题和正文或选择积木')
        try:
            with connection() as db:
                if draft.timeline:
                    key = save_timeline(db, draft.title.strip(), draft.text, draft.timeline)
                else:
                    key=add(db,'GRP' if draft.parts else 'TXT',draft.title.strip(),{'文案':draft.text},draft.parts)
                if draft.base:
                    db.execute('INSERT INTO versions VALUES(?,?)',(key,draft.base))
                return key
        except sqlite3.IntegrityError:
            raise HTTPException(422,'来源积木无效')

    @api.post('/star/{key}')
    def favorite(key:str):
        with connection() as db:
            if not db.execute('UPDATE blocks SET star=1-star WHERE id=?',(key,)).rowcount:
                raise HTTPException(404)
        return True

    @api.post('/backup')
    def backup():
        return snapshot()
    @api.post('/recover/{name}')
    def recover(name:str):
        try:
            return drill(name, True)
        except (ValueError,KeyError,sqlite3.Error,OSError,zipfile.BadZipFile) as exc:
            raise HTTPException(422,'恢复失败，请检查磁盘或换用其他恢复点') from exc
    from . import creblock_tags
    creblock_tags.routes(api, connection)
    from . import creblock_products
    creblock_products.routes(api)
    return api
