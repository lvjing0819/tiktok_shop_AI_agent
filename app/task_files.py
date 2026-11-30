"""Task-bound encrypted text attachments; never expose host paths to agents."""
import base64
import hashlib
import json
import os
import re
import stat
import time
from uuid import uuid4
from sqlalchemy import select
from app import store, sandbox_files as storage
from app.tool_registry import ExecutionError

KIND='task_file'
MAX_FILE=1024*1024
MAX_TOTAL=4*MAX_FILE
MAX_COUNT=8


def validate_name(name):
    if (not isinstance(name,str) or not re.fullmatch(r'[\w -]{1,100}\.(txt|csv|json|md)',name,re.UNICODE)
        or name.startswith('.') or '..' in name):raise ExecutionError('仅支持普通文件名的 txt、csv、json、md 文件')
    return name


def validate_content(raw):
    if not isinstance(raw,bytes) or len(raw)>MAX_FILE:raise ExecutionError('单文件不能超过1MiB')
    try:text=raw.decode('utf-8-sig')
    except UnicodeError:raise ExecutionError('当前仅支持UTF-8文本文件，不支持压缩包、PDF或Excel文件') from None
    known=[v for k,v in os.environ.items() if len(v)>=8 and re.search(r'SECRET|TOKEN|API_KEY|PASSWORD|ARTIFACT_KEY|HMAC_KEY|SIGNING_KEY|ENCRYPTION_KEY',k,re.I)]
    if '\0' in text or any(v in text for v in known) or re.search(r'-----BEGIN .*PRIVATE KEY|\bBearer\s+\S+|<\s*(script|html|iframe)\b|(?:access_token|refresh_token|api_key|app_secret)\s*["\x27]?\s*[:=]',text,re.I):
        raise ExecutionError('文件包含凭据、二进制或活动内容，已拒绝接收；该检查不等于完整内容安全扫描')
    return raw


def decode(encoded):
    try:
        if not isinstance(encoded,str) or len(encoded)>MAX_FILE*4//3+8:raise ValueError()
        return validate_content(base64.b64decode(encoded,validate=True))
    except (ValueError,TypeError):raise ExecutionError('文件编码或大小无效') from None


def metadata(item):
    return {**{k:v for k,v in item.items() if k not in ('blob_key',)},'file_id':item['id'],'storage_kind':KIND}


def event(conn,workspace,item,action):
    storage.event(conn,workspace,item,action,file_id=item['id'],actor='owner' if action in ('uploaded','bound','deleted','downloaded') else 'executor',name=item['name'],sha256=item['sha256'],size=item['size'])


def save(workspace,name,raw,allow_model,*,ctx=None,conn=None):
    validate_name(name);validate_content(raw)
    if type(allow_model) is not bool:raise ExecutionError('模型授权值必须明确为真或假')
    key=str(uuid4());run_id=ctx['run_id'] if ctx else None
    item={'id':key,'name':name,'size':len(raw),'sha256':hashlib.sha256(raw).hexdigest(),'allow_model':allow_model,
          'key_id':storage.key_id(),'run_id':run_id,'created_at':time.time(),'state':'available','source':'output' if ctx else 'upload',
          'step_id':ctx.get('step_id') if ctx else None,'attempt_id':ctx.get('attempt_id') if ctx else None}
    packet=json.dumps({'workspace':workspace,'id':key,'sha256':item['sha256'],'body':base64.b64encode(raw).decode()},separators=(',',':')).encode()
    storage._write(workspace,key,storage.cipher().encrypt(packet))
    def record(target,action):
        if target.dialect.name=='postgresql':
            # Workspace-wide quota/attachment binding lock, also used by bind.
            from sqlalchemy import text
            target.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':int.from_bytes(hashlib.sha256(('task-files:'+workspace).encode()).digest()[:8],'big',signed=True)})
        rows=[json.loads(r[0]) for r in target.execute(select(store.records.c.payload).where(store.records.c.kind==KIND,store.records.c.shop==workspace))]
        available=[i for i in rows if i['state']=='available']
        if len(available)>=128 or sum(i['size'] for i in available)+len(raw)>64*MAX_FILE:raise ExecutionError('工作区文件配额已满，请删除不再使用的已结束任务文件')
        store.put(target,KIND,item,workspace);event(target,workspace,item,action)
    try:
        if conn is None:
            with store.db(write=True) as opened:record(opened,'uploaded')
        else:record(conn,'published')
    except BaseException as exc:
        from app.audit_ledger import AuditError
        if not (isinstance(exc,AuditError) and exc.committed):storage._unlink(workspace,key)
        raise
    return metadata(item)


def get(workspace,key,conn=None):
    item=store.get(key,KIND,workspace,conn)
    if not item or item['state']!='available':raise LookupError('文件不存在或已删除')
    return item


def read(workspace,key):
    item=get(workspace,key);fd=storage._directory(workspace)
    try:
        src=os.open(storage._filename(key),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(src,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError()
            encrypted=f.read(MAX_FILE*3+4096)
            if len(encrypted)>=MAX_FILE*3+4096:raise ValueError()
        packet=json.loads(storage.cipher().decrypt(encrypted))
        raw=base64.b64decode(packet['body'],validate=True)
        if packet['workspace']!=workspace or packet['id']!=key or packet['sha256']!=item['sha256'] or len(raw)!=item['size'] or hashlib.sha256(raw).hexdigest()!=item['sha256']:raise ValueError()
        return item,validate_content(raw)
    except Exception as exc:
        if isinstance(exc,ExecutionError):raise
        raise ExecutionError('加密文件读取或完整性校验失败') from None
    finally:os.close(fd)


def planning_files(workspace,keys,conn=None):
    if len(keys)>MAX_COUNT or len(set(keys))!=len(keys):raise ExecutionError('文件数量超限或重复')
    items=[get(workspace,k,conn) for k in keys]
    if any(i['run_id'] is not None for i in items):raise ExecutionError('文件已绑定其他任务，请重新上传')
    if any(not i['allow_model'] for i in items):raise ExecutionError('请先授权文件内容及执行输出用于百炼分析')
    if sum(i['size'] for i in items)>MAX_TOTAL:raise ExecutionError('任务输入文件总量不能超过4MiB')
    return [metadata(i) for i in items]


def bind(conn,workspace,run_id,keys):
    if keys:
        conn.execute(select(store.records.c.id).where(store.records.c.kind==KIND,store.records.c.shop==workspace,store.records.c.id.in_(sorted(keys))).order_by(store.records.c.id).with_for_update()).all()
    items=planning_files(workspace,keys,conn)
    for i in items:
        original=get(workspace,i['id'],conn);original['run_id']=run_id;store.put(conn,KIND,original,workspace);event(conn,workspace,original,'bound')


def inputs(ctx,keys):
    if len(keys)>MAX_COUNT or len(set(keys))!=len(keys):raise ExecutionError('输入文件数量无效')
    result=[];total=0
    with store.db(write=True) as conn:
        run=store.get(ctx['run_id'],'operation_run',ctx['workspace'],conn)
        if not run:raise ExecutionError('仅允许运营任务读取文件')
        for key in keys:
            item=get(ctx['workspace'],key,conn)
            if item['run_id']!=ctx['run_id'] or not item['allow_model']:raise ExecutionError('文件未授权给此任务及模型')
            if item['source']=='output':
                state=run['steps'].get(item['step_id'],{})
                plan_step=next((s for s in run['plan']['steps'] if s['id']==ctx['step_id']),{})
                if item['step_id'] not in plan_step.get('depends_on',[]) or state.get('status')!='completed' or state.get('attempt_id')!=item['attempt_id']:
                    raise ExecutionError('只能读取当前版本已完成直接依赖步骤的文件')
            _,raw=read(ctx['workspace'],key);total+=len(raw)
            event(conn,ctx['workspace'],{**item,'step_id':ctx['step_id'],'attempt_id':ctx['attempt_id']},'read_for_execution')
            result.append({'name':item['id']+'.'+item['name'].rsplit('.',1)[1],'file_id':item['id'],'original_name':item['name'],'content_b64':base64.b64encode(raw).decode(),'sha256':item['sha256']})
    if total>MAX_TOTAL:raise ExecutionError('本次输入总量不能超过4MiB')
    return result


def publish(ctx,bundle,expected):
    if not isinstance(bundle,list) or len(bundle)!=len(expected) or len(set(expected))!=len(expected):raise ExecutionError('文件产物清单不匹配')
    checked=[];total=0
    for row in bundle:
        if not isinstance(row,dict) or set(row)!={'name','content_b64','sha256'} or row['name'] not in expected:raise ExecutionError('未授权的文件产物')
        validate_name(row['name']);raw=decode(row['content_b64']);total+=len(raw)
        if hashlib.sha256(raw).hexdigest()!=row['sha256'] or row['name'] in [r[0] for r in checked]:raise ExecutionError('产物校验失败')
        checked.append((row['name'],raw))
    if total>MAX_TOTAL:raise ExecutionError('产物总量超限')
    saved=[]
    try:
        with store.db(write=True) as conn:
            ctx['assert_current'](conn)
            for name,raw in checked:saved.append(save(ctx['workspace'],name,raw,True,ctx=ctx,conn=conn))
        return saved
    except BaseException as exc:
        from app.audit_ledger import AuditError
        if isinstance(exc,AuditError) and exc.committed:raise
        for i in saved:storage._unlink(ctx['workspace'],i['id'])
        raise


def delete(workspace,key):
    with store.db(write=True) as conn:
        conn.execute(select(store.records.c.id).where(store.records.c.kind==KIND,store.records.c.shop==workspace,store.records.c.id==key).with_for_update()).first()
        item=get(workspace,key,conn)
        if item['run_id']:
            run=store.get(item['run_id'],'operation_run',workspace,conn)
            if run and run['status'] not in ('completed','cancelled','failed'):raise ExecutionError('未结束任务引用的文件不能删除')
        item['state']='deleted';store.put(conn,KIND,item,workspace);event(conn,workspace,item,'deleted')
    storage._unlink(workspace,key)
    return {'deleted':True}
