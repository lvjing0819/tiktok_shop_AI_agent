"""Local, immutable content blocks. Never write to the media catalog."""
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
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
        CREATE TABLE IF NOT EXISTS parts(
          parent TEXT REFERENCES blocks(id), pos INTEGER, child TEXT REFERENCES blocks(id),
          PRIMARY KEY(parent,pos));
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
        for name, checksum in manifest.items():
            if digest(z.read(name)) != checksum:
                raise ValueError('校验失败')
        with destination.open('xb') as out:
            out.write(z.read('blocks.sqlite3'))
    with closing(sqlite3.connect(destination)) as db:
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
                            'frontend/vite.config.*','frontend/*.html','requirements*.txt','skills/**/SKILL.md','docs/creblock*']:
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


async def worker():
    while True:
        try:
            await asyncio.to_thread(snapshot, False)
        except HTTPException:
            pass
        except Exception:
            logging.exception('CreBlock backup failed')
        await asyncio.sleep(900)


def add(db, kind, title, data, parts=(), key=None):
    key = key or kind+'-'+uuid4().hex
    db.execute('INSERT INTO blocks(id,kind,title,data) VALUES(?,?,?,?)',
               (key,kind,title,json.dumps(data,ensure_ascii=False)))
    db.executemany('INSERT INTO parts VALUES(?,?,?)',[(key,i,v) for i,v in enumerate(parts)])
    return key


class Draft(BaseModel):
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
        online=connected()
        return dict(items=list(items.values()),online=online,
                    latest=max((p.name for p in BACKUPS.glob('cb-*.zip')),default=None) if online else None)

    @api.post('')
    def create(draft:Draft):
        if not draft.title.strip() or not (draft.text.strip() or draft.parts):
            raise HTTPException(422,'请填写标题和正文或选择积木')
        try:
            with connection() as db:
                return add(db,'GRP' if draft.parts else 'TXT',draft.title.strip(),{'文案':draft.text},draft.parts)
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
    return api
