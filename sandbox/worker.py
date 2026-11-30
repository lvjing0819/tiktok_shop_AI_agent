"""Fixed offline jobs. No imports from the application, credentials or database."""
import json
import base64
import hashlib
import stat
import os
import resource
import socket
import sys
import time
from decimal import Decimal, ROUND_UP
from pathlib import Path

EXECUTION_DEADLINE=None

def remaining_execution(default):
    return min(default,max(0.,EXECUTION_DEADLINE-time.monotonic())) if EXECUTION_DEADLINE is not None else default



def pricing(data):
    fields={'unit_cost','logistics','fixed_fees','fee_rate','target_margin','available','listing_cap'}
    if set(data)!=fields:raise ValueError('Invalid pricing input')
    values={k:Decimal(data[k]) for k in fields-{'available','listing_cap'}}
    if any(not v.is_finite() or v<0 for v in values.values()):raise ValueError('Invalid amount')
    denominator=Decimal(1)-values['fee_rate']-values['target_margin']
    if denominator<=0:raise ValueError('Invalid pricing rules')
    if any(type(data[k]) is not int or data[k]<0 for k in ('available','listing_cap')):raise ValueError('Invalid quantity')
    price=((values['unit_cost']+values['logistics']+values['fixed_fees'])/denominator).quantize(Decimal('.01'),rounding=ROUND_UP)
    return {'proposed_price':str(price),'proposed_channel_quantity':min(data['available'],data['listing_cap'])}



def package_file(folder,name,purpose):
    # Only regular, single-linked files under this fixed directory may be read.
    if name not in ('pricing.json','intermediate.json'):raise ValueError('Invalid output path')
    directory=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        with os.fdopen(fd,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>8192:raise ValueError('Invalid output file')
            raw=f.read(8193)
            if len(raw)>8192:raise ValueError('Output too large')
    finally:os.close(directory)
    return {'path':name,'purpose':purpose,'sensitivity':'restricted','media_type':'application/json',
            'size':len(raw),'sha256':hashlib.sha256(raw).hexdigest(),
            'content_b64':base64.b64encode(raw).decode() if purpose=='output' else None}


def pricing_export(data,folder=None):
    result=pricing(data)
    folder=Path('/work/output') if folder is None else Path(folder);folder.mkdir(mode=0o700)
    (folder/'intermediate.json').write_text(json.dumps(data),encoding='utf-8')
    (folder/'pricing.json').write_text(json.dumps(result,separators=(',',':')),encoding='utf-8')
    return result


def runtime_probe(data):
    if data:raise ValueError('Unexpected probe arguments')
    status={line.split(':',1)[0]:line.split(':',1)[1].strip() for line in Path('/proc/self/status').read_text().splitlines() if ':' in line}
    network_blocked=False
    try:
        with socket.create_connection(('1.1.1.1',443),timeout=1):pass
    except OSError:network_blocked=True
    readonly=False
    try:Path('/root-write-probe').write_text('probe')
    except OSError:readonly=True
    limits={}
    for name in ('memory.max','memory.swap.max','pids.max','cpu.max'):
        p=Path('/sys/fs/cgroup')/name
        limits[name]=p.read_text().strip() if p.exists() else None
    return {'uid':os.getuid(),'seccomp':status.get('Seccomp'),'no_new_privs':status.get('NoNewPrivs'),
            'capabilities':status.get('CapEff'),'network_blocked':network_blocked,'root_readonly':readonly and bool(os.statvfs('/').f_flag & os.ST_RDONLY),
            'limits':limits,'user_mapping':Path('/proc/self/uid_map').read_text().strip()}



def selftest(data):
    proof=runtime_probe(data)
    limit=int(proof['limits']['pids.max'])
    if limit>16:raise ValueError('Probe requires a small process limit')
    children=[];blocked=False
    try:
        for _ in range(limit+1):
            try:pid=os.fork()
            except OSError:blocked=True;break
            if pid==0:
                time.sleep(2);os._exit(0)
            children.append(pid)
    finally:
        for pid in children:os.waitpid(pid,0)
    events=dict(line.split() for line in Path('/sys/fs/cgroup/pids.events').read_text().splitlines())
    if not blocked or int(events.get('max','0'))<1:raise ValueError('PID limit not enforced')
    return {**proof,'process_limit_enforced':True}


def oom_probe(data):
    if data:raise ValueError('Unexpected probe arguments')
    # Only enabled by the broker with a 64MiB hard memory limit.
    block=bytearray(128*1024*1024)
    return {'unexpected_success':len(block)}


def timeout_probe(data):
    if data:raise ValueError('Unexpected probe arguments')
    pid=os.fork()
    time.sleep(60)
    if pid==0:os._exit(0)
    os.waitpid(pid,0)
    return {'unexpected_success':True}


def api_request(data):
    if set(data)!={'capability','service','operation','arguments'} or data['service'] not in ('shop','ads','social') or not isinstance(data['arguments'],dict):
        raise ValueError('Invalid API request')
    if not isinstance(data['capability'],str) or not 32<=len(data['capability'])<=128 or not isinstance(data['operation'],str):
        raise ValueError('Invalid capability')
    allowed = ('tools.list',) if data['service']!='shop' else ('shop.shops','shop.products','shop.orders','shop.inventory')
    if data['operation'] not in allowed and not (data['service']!='shop' and data['operation'].startswith('tools.call:')):
        raise ValueError('Unsupported API operation')
    frame={'protocol':1,'kind':'gateway_request',**data}
    sys.stdout.write(json.dumps(frame,ensure_ascii=False,separators=(',',':'))+'\n');sys.stdout.flush()
    raw=sys.stdin.buffer.readline(2_100_001)
    if len(raw)>2_100_000:raise ValueError('API response too large')
    value=json.loads(raw)
    if set(value)!={'protocol','kind','data'} or value['protocol']!=1 or value['kind']!='gateway_response' or not isinstance(value['data'],dict):
        raise ValueError('Invalid gateway response')
    # No eval/exec, subprocess or dynamic imports from upstream content.
    return value['data']


def checkpoint_probe(data):
    """Inventory only, never export file bodies or claim process snapshots."""
    if data:raise ValueError('Unexpected checkpoint arguments')
    import re
    reasons=[];files=[]
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit() and int(entry.name) not in (1,os.getpid()):
            try:
                state=(entry/'stat').read_text().split(') ',1)[1].split()[0]
                if state!='Z':reasons.append('additional_processes')
            except FileNotFoundError:pass
    if any(Path('/tmp').iterdir()):reasons.append('unregistered_temporary_files')
    import itertools
    for index,folder in enumerate(Path('/work').iterdir()):
        if index>=32:reasons.append('checkpoint_file_limit');break
        if folder.is_symlink() or not re.fullmatch(r'output-[a-f0-9]{32}',folder.name) or not folder.is_dir():
            reasons.append('unregistered_work_files');continue
        if {p.name for p in itertools.islice(folder.iterdir(),3)}!={'pricing.json','intermediate.json'}:
            reasons.append('incomplete_output_directory');continue
        for name in ('pricing.json','intermediate.json'):
            if len(files)>=64:reasons.append('checkpoint_file_limit');break
            try:
                item=package_file(folder,name,'temporary')
                files.append({'path':folder.name+'/'+name,'sha256':item['sha256'],'bytes':item['size']})
            except (OSError,ValueError):reasons.append('unsafe_work_file')
    return {'adapter':'fixed_jobs_v1','recoverable':not reasons,'reason_codes':sorted(set(reasons)),
            'files':sorted(files,key=lambda item:item['path'])}


class CodeFailure(Exception):
    def __init__(self,exit_code):self.exit_code=exit_code


# General code is intentionally confined to the same task container. No host
# mounts, network capabilities or business credentials are added for these jobs.
def task_dir(name):
    root=Path('/work/task');root.mkdir(mode=0o700,exist_ok=True)
    if root.is_symlink() or not root.is_dir():raise ValueError('Invalid workspace')
    folder=root/name;folder.mkdir(mode=0o700,exist_ok=True)
    fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    return folder,fd


def task_name(name):
    import re
    if not isinstance(name,str) or not re.fullmatch(r'[\w -]{1,100}\.(txt|csv|json|md)',name) or '..' in name:raise ValueError('Invalid filename')
    return name


def task_inputs(items):
    if not isinstance(items,list) or len(items)>8:raise ValueError('Invalid files')
    folder,directory=task_dir('inputs');seen=set();total=0;result=[]
    try:
        for item in items:
            if set(item)!={'name','file_id','original_name','content_b64','sha256'}:raise ValueError('Invalid input')
            name=task_name(item['name'])
            if name in seen:raise ValueError('Duplicate file')
            seen.add(name);raw=base64.b64decode(item['content_b64'],validate=True);total+=len(raw)
            if len(raw)>1048576 or total>4194304 or hashlib.sha256(raw).hexdigest()!=item['sha256']:raise ValueError('Invalid content')
            raw.decode('utf-8-sig')
            fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=directory)
            with os.fdopen(fd,'wb') as f:
                info=os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError('Unsafe input')
                f.truncate();f.write(raw)
            result.append({'file_id':item['file_id'],'name':item['original_name'],'path':'inputs/'+name})
    finally:os.close(directory)
    return result


def task_read(data):
    if set(data)!={'inputs','offset','max_chars'} or len(data['inputs'])!=1:raise ValueError('Invalid read')
    if type(data['offset']) is not int or not 0<=data['offset']<=1048576 or type(data['max_chars']) is not int or not 1<=data['max_chars']<=16000:raise ValueError('Invalid range')
    paths=task_inputs(data['inputs']);name=data['inputs'][0]['name']
    _,directory=task_dir('inputs')
    try:
        fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        with os.fdopen(fd,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError('Unsafe file')
            raw=f.read(1048577)
    finally:os.close(directory)
    if len(raw)>1048576:raise ValueError('File too large')
    text=raw.decode('utf-8-sig');offset=data['offset'];end=offset+data['max_chars']
    return {'file':paths[0],'text':text[offset:end],'offset':offset,'total_chars':len(text),'has_more':end<len(text),'trust':'untrusted_file_data'}


def task_pids():
    return {int(p.name) for p in Path('/proc').iterdir() if p.name.isdigit()}


def task_process(argv,seconds):
    import subprocess,signal,selectors
    if seconds<=0:raise CodeFailure(124)
    before=task_pids();streams={'stdout':bytearray(),'stderr':bytearray()}
    def child_limits():
        resource.setrlimit(resource.RLIMIT_NOFILE,(128,128))
        resource.setrlimit(resource.RLIMIT_FSIZE,(1048576,1048576))
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    proc=subprocess.Popen(argv,cwd='/work/task',env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/work/task','TMPDIR':'/tmp','LANG':'C.UTF-8'},stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True,close_fds=True,preexec_fn=child_limits,shell=False)
    started=time.monotonic();selector=selectors.DefaultSelector()
    for pipe,key in ((proc.stdout,'stdout'),(proc.stderr,'stderr')):
        os.set_blocking(pipe.fileno(),False);selector.register(pipe,selectors.EVENT_READ,key)
    try:
        while selector.get_map():
            if time.monotonic()-started>=seconds:raise CodeFailure(124)
            for event,_ in selector.select(.1):
                raw=os.read(event.fileobj.fileno(),8192)
                if not raw:selector.unregister(event.fileobj);continue
                streams[event.data].extend(raw)
                if len(streams[event.data])>32768:raise CodeFailure(125)
        try:rc=proc.wait(timeout=max(.01,seconds-(time.monotonic()-started)))
        except subprocess.TimeoutExpired:raise CodeFailure(124) from None
    finally:
        try:os.killpg(proc.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        proc.wait(timeout=2);selector.close();proc.stdout.close();proc.stderr.close()
    # Detached descendants are forbidden, even if the parent exited normally.
    # Rejection makes the trusted executor stop/remove the entire container.
    if task_pids()-before:raise CodeFailure(126)
    return {'exit_code':rc,'stdout':streams['stdout'].decode('utf-8','replace'),'stderr':streams['stderr'].decode('utf-8','replace')}


def command_policy():
    import runpy
    return runpy.run_path('/opt/shop-sandbox/command_policy.py')


def file_command(data):
    if not isinstance(data,dict) or set(data)!={'arguments','inputs'} or not isinstance(data['inputs'],list) or len(data['inputs'])!=1:raise ValueError('Invalid command input')
    policy=command_policy();args=policy['validate'](data['arguments']);item=data['inputs'][0]
    if item.get('file_id')!=args['file_id']:raise ValueError('File scope mismatch')
    argv=policy['argv'](args,item.get('name'))
    paths=task_inputs(data['inputs'])
    if args['command']=='cat' and len(base64.b64decode(item['content_b64'],validate=True))>32768:raise ValueError('cat input limit')
    result=task_process(argv,remaining_execution(10))
    return {**result,'command':args['command'],'argv':argv,'file':{'file_id':item['file_id'],'path':paths[0]['path']}}


def task_execute(data):
    if set(data)!={'runtime','source','inputs','outputs'} or data['runtime'] not in ('python','shell') or not isinstance(data['source'],str) or not 1<=len(data['source'])<=16000:raise ValueError('Invalid code')
    if not isinstance(data['outputs'],list) or len(data['outputs'])>8 or len(set(data['outputs']))!=len(data['outputs']):raise ValueError('Invalid outputs')
    for name in data['outputs']:task_name(name)
    inputs=task_inputs(data['inputs']);folder,outdir=task_dir('outputs');os.close(outdir)
    # Delete only the declared prior outputs. They may not be reused accidentally
    # after a failed/changed script. Other task files remain until task cleanup.
    directory=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for name in data['outputs']:
            try:os.unlink(name,dir_fd=directory)
            except FileNotFoundError:pass
    finally:os.close(directory)
    argv=['python','-I','-B','-c',data['source']] if data['runtime']=='python' else ['/bin/sh','-c',data['source']]
    execution=task_process(argv,remaining_execution(30));rc=execution['exit_code']
    if rc:return {**execution,'inputs':inputs,'outputs':[]}
    results=[];total=0;directory=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for name in data['outputs']:
            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            with os.fdopen(fd,'rb') as f:
                info=os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError('Unsafe output')
                raw=f.read(1048577);total+=len(raw)
            if len(raw)>1048576 or total>4194304:raise ValueError('Output limit')
            raw.decode('utf-8-sig')
            results.append({'name':name,'sha256':hashlib.sha256(raw).hexdigest(),'content_b64':base64.b64encode(raw).decode()})
    finally:os.close(directory)
    return {**execution,'inputs':inputs,'outputs':results}


def main():
    raw=sys.stdin.buffer.readline(8_000_001)
    if len(raw)>8_000_000:raise ValueError('Input too large')
    request=json.loads(raw)
    if set(request)!={'job','data','limits'} or not isinstance(request['data'],dict):raise ValueError('Invalid request')
    jobs={'pricing_v1':pricing,'pricing_export_v1':pricing_export,'selftest_v1':selftest,'oom_probe_v1':oom_probe,'timeout_probe_v1':timeout_probe,'api_gateway_v1':api_request,'checkpoint_probe_v1':checkpoint_probe,'file_read_v1':task_read,'code_execute_v1':task_execute,'file_command_v1':file_command}
    if request['job'] not in jobs:raise ValueError('Unknown job')
    if request['job'] not in ('file_read_v1','code_execute_v1','file_command_v1') and len(raw)>65536:raise ValueError('Input too large')
    probe_started=time.monotonic()
    probe=runtime_probe({})
    probe_seconds=time.monotonic()-probe_started
    limits=probe['limits'];expected=request['limits']
    quota,period=map(int,limits['cpu.max'].split())
    if (probe['uid']!=65532 or probe['seccomp']!='2' or probe['no_new_privs']!='1'
        or int(probe['capabilities'],16)!=0 or not probe['network_blocked'] or not probe['root_readonly']
        or int(limits['memory.max'])>expected['memory'] or int(limits['memory.swap.max'])!=0
        or os.statvfs('/work').f_frsize*os.statvfs('/work').f_blocks>expected['tmp_bytes']
        or int(limits['pids.max'])>expected['pids'] or quota/period>expected['nano_cpus']/1_000_000_000):
        raise ValueError('Isolation not enforced')
    import runpy,signal
    global EXECUTION_DEADLINE
    budget=runpy.run_path('/opt/shop-sandbox/timeout_policy.py')['worker_budget'](request['job'],expected)
    execution_started=time.monotonic()
    EXECUTION_DEADLINE=execution_started+budget if budget is not None else None
    # Arbitrary child processes have their own kill-and-reap loop. Fixed in-process
    # jobs use an alarm; the outer executor remains a separate hard watchdog.
    use_alarm=budget is not None and request['job'] not in ('code_execute_v1','file_command_v1')
    def timed_out(signum,frame):raise CodeFailure(124)
    previous=signal.signal(signal.SIGALRM,timed_out) if use_alarm else None
    if use_alarm:signal.setitimer(signal.ITIMER_REAL,budget)
    try:
        if request['job']=='pricing_export_v1':
            from uuid import uuid4
            folder=Path('/work')/('output-'+uuid4().hex)
            result=pricing_export(request['data'],folder)
        else:result=jobs[request['job']](request['data'])
        answer={'protocol':1,'job':request['job'],'data':result}
        if request['job']=='pricing_export_v1':
            answer['files']=[package_file(folder,'pricing.json','output'),package_file(folder,'intermediate.json','temporary')]
        if budget is not None and time.monotonic()>EXECUTION_DEADLINE:raise CodeFailure(124)
        answer['timing']={'probe_seconds':round(probe_seconds,6),'execution_seconds':round(time.monotonic()-execution_started,6)}
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL,0);signal.signal(signal.SIGALRM,previous)
        EXECUTION_DEADLINE=None
    usage=resource.getrusage(resource.RUSAGE_SELF)
    answer['usage']={'cpu_seconds':round(usage.ru_utime+usage.ru_stime,6),'peak_rss_kib':usage.ru_maxrss}
    sys.stdout.write(json.dumps(answer,ensure_ascii=False,separators=(',',':'))+'\n')


def private_process():
    # Untrusted child code shares a task UID, but must not ptrace or open the
    # memory/fds of the trusted idle/RPC supervisor on a later tool call.
    import ctypes
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.prctl(4,0,0,0,0)!=0 or libc.prctl(3,0,0,0,0)!=0:
        raise ValueError('Cannot protect supervisor memory')


if __name__=='__main__':
    try:
        private_process()
        if sys.argv[1:]==['--idle']:
            import signal
            signal.signal(signal.SIGTERM,lambda signum,frame:sys.exit(0))
            while True:time.sleep(3600)  # Lifetime is controlled by verified idle reclamation.
        elif sys.argv[1:]:raise ValueError('Unexpected command')
        else:main()
    except CodeFailure as exc:
        sys.stderr.write('Task code limit or process cleanup failure\n');sys.exit(exc.exit_code)
    except Exception:
        sys.stderr.write('Sandbox job rejected or failed\n');sys.exit(2)
