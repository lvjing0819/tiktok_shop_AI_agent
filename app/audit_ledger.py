"""Append-only event history, authenticated hash chains and external checkpoints.

Database owners / host administrators can remove enforcement. This is tamper
resistance and detection, not a claim of protection from a compromised host.
"""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import time
from uuid import uuid4
from sqlalchemy import (MetaData,Table,Column,String,Text,BigInteger,Integer,Index,
                        CheckConstraint,select,inspect,text,literal)
from sqlalchemy.engine import make_url
from app import store

metadata=MetaData()
events=Table('audit_events_v1',metadata,
    Column('workspace',String(100),primary_key=True),Column('seq',BigInteger,primary_key=True),
    Column('event_id',String(36),unique=True,nullable=False),Column('protocol',Integer,nullable=False),
    Column('recorded_ns',BigInteger,nullable=False),Column('source_kind',String(40),nullable=False),
    Column('source_id',String(100),nullable=False),Column('run_id',String(100)),
    Column('payload',Text,nullable=False),Column('prev_hash',String(64),nullable=False),
    Column('event_hash',String(64),nullable=False),Column('mac',String(64),nullable=False),
    Column('key_id',String(16),nullable=False),CheckConstraint('seq > 0'),CheckConstraint('protocol = 1'))
Index('audit_source_v1',events.c.workspace,events.c.source_kind,events.c.source_id)
Index('audit_run_v1',events.c.workspace,events.c.run_id,events.c.seq)
ZERO='0'*64
KINDS=frozenset({'sandbox_run','sandbox_call','sandbox_file_event','sandbox_resource_alert','agent_event','tool_trace','agent_call'})
ALERT_KIND='audit_integrity_alert'
_VERIFIED=set()
SQLITE_GUARDS={
 'audit_v1_no_update':"CREATE TRIGGER audit_v1_no_update BEFORE UPDATE ON audit_events_v1 BEGIN SELECT RAISE(ABORT, 'audit_append_only'); END",
 'audit_v1_no_delete':"CREATE TRIGGER audit_v1_no_delete BEFORE DELETE ON audit_events_v1 BEGIN SELECT RAISE(ABORT, 'audit_append_only'); END",
 'audit_v1_no_replace':"CREATE TRIGGER audit_v1_no_replace BEFORE INSERT ON audit_events_v1 WHEN EXISTS (SELECT 1 FROM audit_events_v1 WHERE (workspace = NEW.workspace AND seq = NEW.seq) OR event_id = NEW.event_id) BEGIN SELECT RAISE(ABORT, 'audit_append_only'); END",
}
PG_GUARDS={'audit_v1_no_update':19,'audit_v1_no_delete':11,'audit_v1_no_truncate':34}
PG_BODY="BEGIN RAISE EXCEPTION 'audit_append_only'; END;"


class AuditError(RuntimeError):
    def __init__(self,code,message='审计完整性保护未通过，操作已停止',*,committed=False,seq=None):
        super().__init__(message);self.code=code;self.committed=committed;self.seq=seq


def canonical(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(value):return hashlib.sha256(canonical(value).encode()).hexdigest()
def namespace():
    explicit=os.getenv('AUDIT_DATABASE_ID','')
    if explicit:
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}',explicit):raise AuditError('AUDIT_CONFIG')
        return explicit if re.fullmatch('[0-9a-f]{64}',explicit) else hashlib.sha256(('explicit:'+explicit).encode()).hexdigest()
    url=make_url(store.database_url());backend=url.get_backend_name()
    identity=(backend,str(Path(url.database or 'shop.sqlite').expanduser().absolute())) if backend=='sqlite' else (backend,url.host,url.port,url.database)
    return digest(identity)


def guards(conn):
    if conn.dialect.name=='sqlite':
        actual=dict(conn.exec_driver_sql("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events_v1'").all())
        norm=lambda v:re.sub(r'\s+',' ',v.strip().rstrip(';')).casefold()
        if any(name not in actual or norm(actual[name])!=norm(sql) for name,sql in SQLITE_GUARDS.items()):raise AuditError('AUDIT_SCHEMA')
    elif conn.dialect.name=='postgresql':
        actual={r[0]:(r[1],r[2].strip()) for r in conn.execute(text("SELECT t.tgname,t.tgtype,p.prosrc FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid WHERE t.tgrelid='audit_events_v1'::regclass AND NOT t.tgisinternal AND t.tgenabled='A'"))}
        if any(actual.get(name)!=(bits,PG_BODY) for name,bits in PG_GUARDS.items()):raise AuditError('AUDIT_SCHEMA')
    else:raise AuditError('AUDIT_DATABASE_UNSUPPORTED')


def install(engine):
    with engine.connect() as conn:
        if conn.dialect.name=='sqlite':conn.exec_driver_sql('BEGIN IMMEDIATE')
        else:conn.begin()
        try:
            existed=inspect(conn).has_table(events.name)
            if not existed:
                metadata.create_all(conn)
                if conn.dialect.name=='sqlite':
                    for sql in SQLITE_GUARDS.values():conn.exec_driver_sql(sql)
                elif conn.dialect.name=='postgresql':
                    conn.exec_driver_sql("CREATE OR REPLACE FUNCTION audit_v1_immutable() RETURNS trigger LANGUAGE plpgsql AS $$"+PG_BODY+"$$")
                    for name,action,level in [('audit_v1_no_update','UPDATE','ROW'),('audit_v1_no_delete','DELETE','ROW'),('audit_v1_no_truncate','TRUNCATE','STATEMENT')]:
                        conn.exec_driver_sql(f'CREATE TRIGGER {name} BEFORE {action} ON audit_events_v1 FOR EACH {level} EXECUTE FUNCTION audit_v1_immutable()')
                        conn.exec_driver_sql(f'ALTER TABLE audit_events_v1 ENABLE ALWAYS TRIGGER {name}')
                else:raise AuditError('AUDIT_DATABASE_UNSUPPORTED')
            guards(conn);conn.commit()
        except BaseException as exc:
            conn.rollback()
            if isinstance(exc,AuditError):raise
            if not isinstance(exc,Exception):raise
            raise AuditError('AUDIT_SCHEMA','审计表或不可修改规则未就绪') from None


def lock_chain(conn,workspace):
    if conn.dialect.name=='postgresql':
        key=int.from_bytes(hashlib.sha256(('agent-audit:'+namespace()+':'+workspace).encode()).digest()[:8],'big',signed=True)
        conn.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':key})


@contextmanager
def files_lock():
    root=Path(os.getenv('AUDIT_INTEGRITY_DIR','.audit-integrity')).expanduser().absolute()
    fd=None;lock=None
    try:
        root.mkdir(mode=0o700,parents=True,exist_ok=True)
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);os.fchmod(fd,0o700)
        lock=os.open(namespace()+'.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=fd)
        info=os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise AuditError('AUDIT_STORAGE')
        os.fchmod(lock,0o600);fcntl.flock(lock,fcntl.LOCK_EX)
        yield fd
    except OSError:raise AuditError('AUDIT_STORAGE','审计检查点存储不可用，未降级为无校验日志') from None
    finally:
        if lock is not None:os.close(lock)
        if fd is not None:os.close(fd)


def read_file(fd,name,maximum):
    try:source=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
    except FileNotFoundError:return None
    except OSError:raise AuditError('AUDIT_STORAGE') from None
    with os.fdopen(source,'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&0o077:raise AuditError('AUDIT_STORAGE')
        raw=f.read(maximum+1)
    if len(raw)>maximum:raise AuditError('AUDIT_STORAGE')
    return raw


def write_file(fd,name,raw):
    temporary=namespace()+'.tmp-'+uuid4().hex
    out=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
    try:
        with os.fdopen(out,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
        # Existing checkpoints must be regular, owner-only files as well.
        read_file(fd,name,16384)
        os.replace(temporary,name,src_dir_fd=fd,dst_dir_fd=fd);os.fsync(fd)
    finally:
        try:os.unlink(temporary,dir_fd=fd)
        except FileNotFoundError:pass


def key(fd,conn=None):
    configured=os.getenv('AUDIT_HMAC_KEY','')
    if configured:
        try:value=base64.b64decode(configured.encode(),altchars=b'-_',validate=True)
        except (ValueError,TypeError):raise AuditError('AUDIT_KEY','审计密钥格式无效') from None
        if len(value)!=32:raise AuditError('AUDIT_KEY','审计密钥必须为32字节的Base64值')
        return value
    name=namespace()+'.key';value=read_file(fd,name,32)
    if value is None:
        history=conn.execute(select(events.c.seq).limit(1)).first() if conn is not None else True
        anchors=any(n.startswith(namespace()+'-') and n.endswith('.json') for n in os.listdir(fd))
        if history or anchors:raise AuditError('AUDIT_KEY','已有审计历史或检查点，但密钥丢失；不会自动更换密钥')
        value=os.urandom(32);write_file(fd,name,value)
    if len(value)!=32:raise AuditError('AUDIT_KEY')
    return value


def key_id(value):return hashlib.sha256(value).hexdigest()[:16]
def mac(value,key,domain):return hmac.new(key,domain+value,hashlib.sha256).hexdigest()
def checkpoint_name(workspace):return namespace()+'-'+hashlib.sha256(workspace.encode()).hexdigest()+'.json'
def signed_checkpoint(workspace,seq,tip,secret):
    value={'protocol':1,'database_id':namespace(),'workspace':workspace,'seq':seq,'tip':tip,'key_id':key_id(secret)}
    return {**value,'signature':mac(canonical(value).encode(),secret,b'agent-audit-checkpoint-v1\n')}


def validate_checkpoint(value,workspace,secret):
    if not isinstance(value,dict) or set(value)!={'protocol','database_id','workspace','seq','tip','key_id','signature'}:raise AuditError('AUDIT_CHECKPOINT')
    expected=signed_checkpoint(workspace,value.get('seq'),value.get('tip'),secret)
    if (type(value['seq']) is not int or value['seq']<0 or type(value['protocol']) is not int or value['protocol']!=1
        or not isinstance(value['tip'],str) or not re.fullmatch('[0-9a-f]{64}',value['tip'])
        or value['database_id']!=namespace() or value['workspace']!=workspace or value['key_id']!=key_id(secret)
        or not isinstance(value['signature'],str) or not hmac.compare_digest(value['signature'],expected['signature'])
        or (value['seq']==0 and value['tip']!=ZERO)):raise AuditError('AUDIT_CHECKPOINT')
    return value


def checkpoint(fd,workspace,secret,*,create=False):
    raw=read_file(fd,checkpoint_name(workspace),16384)
    if raw is None:
        if not create:raise AuditError('AUDIT_CHECKPOINT_MISSING')
        value=signed_checkpoint(workspace,0,ZERO,secret);write_file(fd,checkpoint_name(workspace),canonical(value).encode());return value
    try:value=json.loads(raw)
    except ValueError:raise AuditError('AUDIT_CHECKPOINT') from None
    return validate_checkpoint(value,workspace,secret)


def reference_prefix(workspace):return checkpoint_name(workspace)[:-5]+'-reference-'


def save_reference(fd,workspace,reference,secret):
    validate_checkpoint(reference,workspace,secret)
    prefix=reference_prefix(workspace);name=prefix+str(reference['seq'])+'-'+reference['tip']+'.json'
    old=read_file(fd,name,16384)
    if old is not None:
        if json.loads(old)!=reference:raise AuditError('AUDIT_CHECKPOINT')
        return
    if sum(n.startswith(prefix) and n.endswith('.json') for n in os.listdir(fd))>=1000:raise AuditError('AUDIT_REFERENCE_LIMIT')
    write_file(fd,name,canonical(reference).encode())


def check_references(fd,conn,workspace,secret):
    prefix=reference_prefix(workspace)
    for name in os.listdir(fd):
        if not (name.startswith(prefix) and name.endswith('.json')):continue
        try:value=json.loads(read_file(fd,name,16384))
        except (ValueError,TypeError):raise AuditError('AUDIT_CHECKPOINT') from None
        check_anchor(conn,workspace,validate_checkpoint(value,workspace,secret),secret)


def envelope(row,payload):
    return {k:row[k] for k in ('workspace','seq','event_id','protocol','recorded_ns','source_kind','source_id','run_id')}|{'payload':payload}

def event_digest(row,payload):
    return hashlib.sha256(b'agent-audit-event-v1\n'+row['prev_hash'].encode()+b'\n'+canonical(envelope(row,payload)).encode()).hexdigest()


def validate_row(row,secret,previous=None):
    try:
        payload=json.loads(row['payload'])
        valid=(row['protocol']==1 and type(row['seq']) is int and row['seq']>0 and canonical(payload)==row['payload']
               and row['key_id']==key_id(secret) and re.fullmatch('[0-9a-f]{64}',row['prev_hash'])
               and (previous is None or row['prev_hash']==previous)
               and hmac.compare_digest(row['event_hash'],event_digest(row,payload))
               and hmac.compare_digest(row['mac'],mac(row['event_hash'].encode(),secret,b'agent-audit-signature-v1\n')))
    except (ValueError,TypeError,KeyError):valid=False
    if not valid:raise AuditError('AUDIT_EVENT_MISMATCH',seq=row['seq'])


def tail(conn,workspace):return conn.execute(select(events).where(events.c.workspace==workspace).order_by(events.c.seq.desc()).limit(1)).mappings().first()


def check_anchor(conn,workspace,anchor,secret):
    if anchor['seq']:
        row=conn.execute(select(events).where(events.c.workspace==workspace,events.c.seq==anchor['seq'])).mappings().first()
        if row is None:raise AuditError('AUDIT_TRUNCATED',seq=anchor['seq'])
        validate_row(row,secret)
        if not hmac.compare_digest(row['event_hash'],anchor['tip']):raise AuditError('AUDIT_CHECKPOINT_MISMATCH',seq=anchor['seq'])


def scan(conn,workspace,secret,*,after=0,previous=ZERO):
    seq=after;tip=previous
    query=select(events).where(events.c.workspace==workspace)
    if after>0:query=query.where(events.c.seq>after)
    for row in conn.execute(query.order_by(events.c.seq)).mappings().yield_per(200):
        if row['seq']!=seq+1:raise AuditError('AUDIT_SEQUENCE_GAP',seq=seq+1)
        validate_row(row,secret,tip);seq=row['seq'];tip=row['event_hash']
    return seq,tip


def append(conn,workspace,kind,source_id,payload,run_id=None):
    guards(conn);lock_chain(conn,workspace)
    blocked=store.get(workspace,ALERT_KIND,workspace,conn)
    if blocked and blocked.get('active'):raise AuditError('AUDIT_BLOCKED','审计校验告警尚未解除，请修复并重新校验')
    latest=tail(conn,workspace)
    with files_lock() as fd:
        secret=key(fd,conn);anchor=checkpoint(fd,workspace,secret,create=latest is None)
        check_anchor(conn,workspace,anchor,secret);check_references(fd,conn,workspace,secret)
        scope=(namespace(),os.getenv('AUDIT_INTEGRITY_DIR','.audit-integrity'),workspace,key_id(secret))
        if scope not in _VERIFIED:
            seq,tip=scan(conn,workspace,secret)
            if len(_VERIFIED)>4096:_VERIFIED.clear()
            _VERIFIED.add(scope)
        else:seq,tip=scan(conn,workspace,secret,after=anchor['seq'],previous=anchor['tip'])
        if latest is None and seq!=0:raise AuditError('AUDIT_SEQUENCE_GAP')
        if seq<anchor['seq']:raise AuditError('AUDIT_TRUNCATED')
        row={'workspace':workspace,'seq':seq+1,'event_id':str(uuid4()),'protocol':1,'recorded_ns':time.time_ns(),
             'source_kind':kind,'source_id':source_id,'run_id':run_id,'prev_hash':tip,'key_id':key_id(secret),'payload':canonical(payload)}
        if len(row['payload'].encode())>16384:raise AuditError('AUDIT_EVENT_LIMIT')
        row['event_hash']=event_digest(row,payload);row['mac']=mac(row['event_hash'].encode(),secret,b'agent-audit-signature-v1\n')
        inserted=conn.execute(events.insert().values(**row))
        if inserted.rowcount!=1:raise AuditError('AUDIT_INSERT_BLOCKED')
        conn.info.setdefault('audit_heads',{})[workspace]=signed_checkpoint(workspace,row['seq'],row['event_hash'],secret)
        return row


def flush(heads):
    if not heads:return
    try:
        with files_lock() as fd:
            secret=key(fd)
            for workspace,head in heads.items():
                validate_checkpoint(head,workspace,secret);old=checkpoint(fd,workspace,secret)
                if old['seq']>head['seq']:continue  # A later committed writer sealed first.
                if old['seq']==head['seq']:
                    if old['tip']!=head['tip']:raise AuditError('AUDIT_CHECKPOINT_MISMATCH')
                    continue
                write_file(fd,checkpoint_name(workspace),canonical(head).encode())
    except Exception as exc:
        code=exc.code if isinstance(exc,AuditError) else 'AUDIT_STORAGE'
        raise AuditError(code,'数据库已提交，但审计检查点保存失败；请先校验和补齐检查点，不要自动重试业务操作',committed=True) from None


def summary(kind,item):
    from app.sandbox_failure import safe_text
    def clean(value,depth=0):
        if depth>6:return '[limited]'
        if isinstance(value,str):return safe_text(value,limit=600,redact_urls=True)
        if value is None or type(value) in (bool,int):return value
        if type(value) is float:return value if math.isfinite(value) else None
        if isinstance(value,list):return [clean(v,depth+1) for v in value[:30]]
        if isinstance(value,dict):return {str(k):clean(v,depth+1) for k,v in list(value.items())[:40] if not re.search('secret|token|password|authorization|capability|lease_owner',str(k),re.I)}
        return '[unsupported]'
    fields=('id','run_id','run_status','step','step_id','attempt_id','sandbox_id','source_kind','source_id','status','action','actor','kind',
            'revision','plan_revision','state_version','plan_hash','binding_hashes','effect','tool','tool_version','binding_hash','policy_version',
            'error_code','reason','input_checksum','output_checksum','command_policy','command_argv','call_count','recovery_retries_used',
            'runtime_state_required','checkpoint_ready','restore_ready','requires_attention','attention_reason',
            'scope','stopped_confirmed','resource_trip','resource_stop_confirmed','resource_error','code','active',
            'file_id','name','size','sha256','purpose','sensitivity','approved','steps','gateway',
            'phase_timings','timeout_policy','network_timeout_policy','host_validation')
    result={k:clean(item[k]) for k in fields if k in item}
    if item.get('resource_trip') and isinstance(item.get('resources'),dict):
        result['resources']={k:clean(v) for k,v in item['resources'].items() if k in ('pids','pid_limit','pressure_samples','cpu_percent','memory_percent')}
    if 'arguments' in item:result['arguments_hash']=digest(item['arguments'])
    if isinstance(item.get('observation'),dict):result['failure']={k:clean(item['observation'][k]) for k in ('code','type','stopped_confirmed','external_effect','automatic_retry') if k in item['observation']}
    return result


def observe(conn,workspace,kind,item,previous=None,*,action=None):
    if kind not in KINDS:return
    current=summary(kind,item)
    if action is None and previous is not None and current==summary(kind,previous):return
    append(conn,workspace,kind,item['id'],{'action':action or ('created' if previous is None else 'changed'),'summary':current},item.get('run_id'))


def verify(workspace,expected=None):
    result={'valid':False,'fully_checkpointed':False,'workspace':workspace,'database_id':namespace()}
    try:
        with store.db(write=True) as conn:
            guards(conn);lock_chain(conn,workspace);latest=tail(conn,workspace)
            with files_lock() as fd:
                # A brand-new workspace has no history yet. No key is needed.
                raw=read_file(fd,checkpoint_name(workspace),16384)
                if latest is None and raw is None and expected is None and not any(n.startswith(reference_prefix(workspace)) and n.endswith('.json') for n in os.listdir(fd)):
                    return {**result,'valid':True,'fully_checkpointed':True,'seq':0,'tip':ZERO,'checkpoint':None,'coverage':'no_events'}
                secret=key(fd,conn);anchor=checkpoint(fd,workspace,secret)
                check_anchor(conn,workspace,anchor,secret)
                if expected is not None:
                    try:reference=validate_checkpoint(expected,workspace,secret)
                    except AuditError:return {**result,'code':'AUDIT_REFERENCE_INVALID'}
                    save_reference(fd,workspace,reference,secret)
                check_references(fd,conn,workspace,secret)
                seq,tip=scan(conn,workspace,secret)
                if seq<anchor['seq']:raise AuditError('AUDIT_TRUNCATED')
                return {**result,'valid':True,'seq':seq,'tip':tip,'checkpoint':anchor,'fully_checkpointed':seq==anchor['seq'],'coverage':'recorded_events_only'}
    except AuditError as exc:
        _VERIFIED.clear()
        return {**result,'code':exc.code,'first_bad_seq':exc.seq}
    except Exception:
        _VERIFIED.clear()
        return {**result,'code':'AUDIT_UNAVAILABLE'}


def record_verification(workspace,result):
    if result.get('code')=='AUDIT_REFERENCE_INVALID':return result
    with store.db(write=True) as conn:
        old=store.get(workspace,ALERT_KIND,workspace,conn) or {}
        value={'id':workspace,'active':not (result.get('valid') and result.get('fully_checkpointed')),
               'code':result.get('code') or ('AUDIT_CHECKPOINT_PENDING' if not result.get('fully_checkpointed') else 'AUDIT_OK'),
               'first_seen':old.get('first_seen',time.time()),'last_checked':time.time(),'verified_seq':result.get('seq'),
               'message':'审计完整性需要处理，请查看校验结果。'}
        store.put(conn,ALERT_KIND,value,workspace)
    if value['active']:logging.getLogger(__name__).error('审计完整性校验未通过：%s',value['code'])
    return result


def seal(workspace):
    result=verify(workspace)
    if not result['valid']:raise AuditError(result['code'])
    if result.get('checkpoint') is None:return result
    with store.db(write=True) as conn:
        guards(conn);lock_chain(conn,workspace)
        with files_lock() as fd:
            secret=key(fd,conn);anchor=checkpoint(fd,workspace,secret);check_anchor(conn,workspace,anchor,secret);check_references(fd,conn,workspace,secret)
            seq,tip=scan(conn,workspace,secret)
            write_file(fd,checkpoint_name(workspace),canonical(signed_checkpoint(workspace,seq,tip,secret)).encode())
    return record_verification(workspace,verify(workspace))


def history(workspace,after=0,limit=100,run_id=None):
    query=select(events).where(events.c.workspace==workspace,events.c.seq>after)
    if run_id:query=query.where(events.c.run_id==run_id)
    with store.db() as conn:
        rows=[dict(row) for row in conn.execute(query.order_by(events.c.seq).limit(limit)).mappings()]
    for row in rows:row['payload']=json.loads(row['payload'])
    return rows


def backfill(workspace,limit=5000):
    imported=0
    while imported<limit:
        with store.db(write=True) as conn:
            guards(conn);lock_chain(conn,workspace)
            exists=select(events.c.seq).where(events.c.workspace==workspace,events.c.source_kind==literal('legacy:')+store.records.c.kind,events.c.source_id==store.records.c.id).exists()
            rows=conn.execute(select(store.records.c.kind,store.records.c.id,store.records.c.payload).where(store.records.c.shop==workspace,store.records.c.kind.in_(KINDS),~exists).order_by(store.records.c.kind,store.records.c.id).limit(min(100,limit-imported))).all()
            if not rows:break
            for kind,key,raw in rows:
                item=json.loads(raw)
                append(conn,workspace,'legacy:'+kind,key,{'action':'legacy_snapshot','historical_integrity':'not_proven','summary':summary(kind,item)},item.get('run_id'));imported+=1
    return {'imported':imported,'limit':limit,'provenance':'legacy_snapshot_not_original_events'}


def workspaces():
    with store.db() as conn:values=set(conn.execute(select(events.c.workspace).distinct()).scalars())
    with files_lock() as fd:
        prefix=namespace()+'-'
        for name in os.listdir(fd):
            if name.startswith(prefix) and name.endswith('.json'):
                raw=read_file(fd,name,16384)
                try:value=json.loads(raw);values.add(value['workspace'])
                except (ValueError,TypeError,KeyError):raise AuditError('AUDIT_CHECKPOINT') from None
    return sorted(values)


_MONITOR_LAST=float('-inf')

def monitor_interval():
    try:value=int(os.getenv('AUDIT_VERIFY_INTERVAL_SECONDS','300'))
    except ValueError:raise AuditError('AUDIT_CONFIG') from None
    if not 10<=value<=86400:raise AuditError('AUDIT_CONFIG')
    return value


def monitor_once(force=False):
    global _MONITOR_LAST
    now=time.monotonic()
    if not force and now-_MONITOR_LAST<monitor_interval():return []
    _MONITOR_LAST=now
    return [record_verification(ws,verify(ws)) for ws in workspaces()]
