"""Operator-only reload of idle, independently launched Agent services.

Run from a native terminal when Codex cannot signal older host processes.
Capture schedulers require --capture-only and an idle check. Never targets standalone invitation runs or joined launchers.
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from urllib.request import Request,urlopen
from dotenv import load_dotenv

ROOT=Path(__file__).resolve().parents[1]
# Direct invocation places scripts/, not the project root, on sys.path.
# Resolve our app before any unrelated installed package named app.
sys.path.insert(0,str(ROOT))
SERVICES={'api':['uvicorn','app.main:app','--host','127.0.0.1','--port','8000'],
          'worker':['app.worker'],'affiliate':['app.affiliate_worker'],'summary':['app.summary_supervisor'],'capture':['app.capture_scheduler']}


def role(arguments):
    try:parts=shlex.split(arguments)
    except ValueError:return None
    if '-m' not in parts:return None
    index=parts.index('-m')
    if len(parts)<=index+1:return None
    module=parts[index+1]
    if module=='app.worker' and len(parts)==index+2:return 'worker'
    if module=='app.affiliate_worker' and len(parts)==index+2:return 'affiliate'
    if module=='app.summary_supervisor' and len(parts)==index+2:return 'summary'
    if module=='app.capture_scheduler' and (len(parts)==index+2 or parts[index+2:]==['--affiliate-only']):return 'capture'
    port=parts[parts.index('--port')+1] if '--port' in parts and parts.index('--port')+1<len(parts) else '8000'
    if module=='uvicorn' and index+2<len(parts) and parts[index+2]=='app.main:app' and '--reload' not in parts and port==SERVICES['api'][-1]:return 'api'
    return None


def listening_pids():
    result=subprocess.run(['/usr/sbin/lsof','-t',f"-iTCP:{SERVICES['api'][-1]}",'-sTCP:LISTEN'],capture_output=True,text=True)
    if getattr(result,'returncode',0) not in (0,1) or (getattr(result,'returncode',0)==1 and getattr(result,'stderr','').strip()):
        raise SystemExit('无法核查API 端口监听进程；没有终止任何进程。')
    return {int(p) for p in result.stdout.split() if p.isdigit()}


def host_processes(api_only=False,capture_only=False,summary_only=False):
    found=subprocess.run(['/usr/sbin/lsof','-a','-d','cwd','-F','p',str(ROOT)],capture_output=True,text=True)
    if found.returncode not in (0,1) or (found.returncode==1 and found.stderr.strip()):
        raise SystemExit('无法核查项目进程的工作目录；没有终止任何进程。')
    pids={int(line[1:]) for line in found.stdout.splitlines() if line.startswith('p') and line[1:].isdigit()}
    pids.discard(os.getpid())
    if api_only:pids.intersection_update(listening_pids())
    targets=[]
    for pid in sorted(pids):
        try:result=subprocess.run(['/bin/ps','-p',str(pid),'-o','ppid=,command='],capture_output=True,text=True)
        except PermissionError:raise SystemExit('当前执行环境禁止调用ps核查服务进程（Operation not permitted）；没有终止任何进程。') from None
        if result.returncode:
            # lsof includes short-lived inspection processes. A process can exit
            # before ps reads it; that is different from a permission failure.
            try:os.kill(pid,0)
            except ProcessLookupError:continue
            except PermissionError:raise SystemExit(f'没有权限核查进程 {pid}；没有终止任何进程。') from None
            raise SystemExit(f'ps核查进程 {pid} 失败（退出码 {result.returncode}），进程仍存在；没有终止任何进程。')
        values=result.stdout.strip().split(None,1)
        if len(values)!=2:continue
        parent,arguments=values;kind=role(arguments)
        if api_only and kind!='api':continue
        if capture_only and kind!='capture':continue
        if summary_only and kind!='summary':continue
        if not capture_only and kind=='capture':continue
        if kind:
            if parent!='1':raise SystemExit('相关服务由联合启动器管理，停止本次重载；请通过原启动器重启，避免影响其他任务。')
            targets.append((pid,kind))
    return targets


def require_idle():
    url=os.getenv('DATABASE_URL','')
    if url and not url.startswith('sqlite:///'):raise SystemExit('此本机重载脚本仅支持SQLite，请先在服务管理器中核对后台任务。')
    path=Path(url[len('sqlite:///'):] if url else os.getenv('DATABASE_PATH','shop.sqlite'))
    if not path.is_absolute():path=ROOT/path
    with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as conn:
        busy=conn.execute("select count(*) from jobs_v2 where state in ('queued','running')").fetchone()[0]
        for kind,payload in conn.execute('select kind,payload from records_v2'):
            value=json.loads(payload)
            if kind in ('operation_run','affiliate_campaign','manual_completion_review') and value.get('status') in ('queued','running','reconciling','reviewing'):
                busy+=1
            if kind=='session' and value.get('busy_until',0)>time.time():busy+=1
    if busy:raise SystemExit('存在排队或执行中的Agent任务，请等待它们结束后重载；没有终止任何进程。')


def capture_records():
    url=os.getenv('DATABASE_URL','')
    if url and not url.startswith('sqlite:///'):raise SystemExit('请通过原服务管理器重载同步调度器。')
    path=Path(url[len('sqlite:///'):] if url else os.getenv('DATABASE_PATH','shop.sqlite'))
    if not path.is_absolute():path=ROOT/path
    with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as conn:
        return [(kind,json.loads(payload)) for kind,payload in conn.execute("select kind,payload from records_v2 where kind in ('capture_schedule','capture_family','capture_service','service_runtime')")]


def require_capture_idle():
    if any(kind in ('capture_schedule','capture_family') and row.get('lease_until',0)>time.time()
           for kind,row in capture_records()):
        raise SystemExit('订单或财务同步仍在运行，请等本轮结束后重载调度器；没有终止任何进程。')


_expected_children={}


def runtime_ready(expected):
    if not expected:return False
    from app.runtime_health import disk_release,EXPIRES_SECONDS
    release=disk_release();now=time.time()
    receipts=[v for kind,v in capture_records() if kind=='service_runtime']
    return all(any((v.get('pid')==pid or role=='summary' and v.get('details',{}).get('supervisor_pid')==pid) and v.get('role')==role and v.get('release')==release and
        v.get('state')=='running' and 0<=now-v.get('heartbeat_at',0)<EXPIRES_SECONDS and
        (role!='capture' or set(v.get('details',{}).get('capture_kinds',[])).issuperset({'orders','finance','affiliate'}))
        for v in receipts) for role,pid in expected.items())


def capture_ready(pids):
    return runtime_ready({'capture':pid for pid in pids})


def ready(api_only=False):
    headers={'Authorization':'Bearer '+os.environ['APP_TOKEN']} if os.getenv('APP_TOKEN') else {}
    try:
        from app.runtime_health import disk_release
        with urlopen(Request(f"http://127.0.0.1:{SERVICES['api'][-1]}/api/system/runtime",headers=headers),timeout=3) as response:
            info=json.load(response)
        expected=disk_release()
        if info.get('loaded_release')!=expected or info.get('expected_release')!=expected:return False
        if _expected_children.get('api') and info.get('api_pid')!=_expected_children['api']:return False
        with urlopen(Request(f"http://127.0.0.1:{SERVICES['api'][-1]}/openapi.json",headers=headers),timeout=3) as response:
            paths=json.load(response).get('paths',{})
        required=('/api/operations/{key}/completion-review','/api/database/catalog','/api/database/notifications',
            '/api/database-sync/progress','/api/database-sync/retry','/api/system/runtime','/api/system/summary/retry',
            '/api/analytics/data-source-runtime','/api/affiliate-data/orders')
        if not all(p in paths for p in required):return False
        if api_only:return True
        if _expected_children:return runtime_ready(_expected_children)
        components={c['role']:c for c in info.get('components',[])}
        return all(components.get(role,{}).get('ready') for role in ('api','worker','affiliate','summary'))
    except Exception:return False


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--check',action='store_true')
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--api-only',action='store_true',help='Only reload the idle API; leave every background service running')
    modes.add_argument('--summary-only',action='store_true',help='Only reload the isolated local summary service')
    modes.add_argument('--capture-only',action='store_true',help='Only reload an idle order/finance scheduler; leave API and all Agent/invitation workers running')
    args=parser.parse_args()
    load_dotenv(ROOT/'.env')
    port=os.getenv('API_PORT','8000')
    if not port.isdigit() or not 1<=int(port)<=65535:raise SystemExit('API_PORT 无效')
    SERVICES['api'][-1]=port
    targets=host_processes(api_only=args.api_only,capture_only=args.capture_only,**({'summary_only':True} if args.summary_only else {}))
    if args.capture_only:require_capture_idle()
    elif not args.summary_only:require_idle()
    if args.api_only:targets=[(pid,kind) for pid,kind in targets if kind=='api']
    if args.capture_only:targets=[(pid,kind) for pid,kind in targets if kind=='capture']
    if args.summary_only:targets=[(pid,kind) for pid,kind in targets if kind=='summary']
    if not args.capture_only and not args.summary_only:
        listeners=listening_pids()
        if listeners-{pid for pid,kind in targets if kind=='api'}:raise SystemExit('API 端口存在未唯一核实的服务，没有终止任何进程。')
    print(json.dumps({'services':[{'pid':pid,'role':kind} for pid,kind in targets],'check_only':args.check},ensure_ascii=False))
    if args.check:return
    for pid,_ in targets:
        try:os.kill(pid,0)
        except ProcessLookupError:pass
        except PermissionError:raise SystemExit('当前环境无权控制旧进程，请在本机终端运行；没有终止任何进程。') from None
    for pid,_ in targets:
        try:os.kill(pid,signal.SIGTERM)
        except ProcessLookupError:pass
        except PermissionError:raise SystemExit('本机拒绝终止旧服务，请使用拥有这些进程的用户在原终端重启；不会启动重复服务。') from None
    for _ in range(100):
        remaining=[]
        for pid,_ in targets:
            try:os.kill(pid,0);remaining.append(pid)
            except ProcessLookupError:pass
        if not remaining:break
        time.sleep(.2)
    if remaining:raise SystemExit('旧服务尚未退出；没有强制终止或启动重复服务，请检查原终端。')
    directory=ROOT/'work'/'agent-services';directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    children=[]
    for kind,arguments in SERVICES.items():
        if args.api_only and kind!='api':continue
        if args.capture_only and kind!='capture':continue
        if args.summary_only and kind!='summary':continue
        if not args.capture_only and kind=='capture':continue
        fd=os.open(directory/(kind+'.log'),os.O_CREAT|os.O_APPEND|os.O_WRONLY,0o600)
        with os.fdopen(fd,'ab') as output:
            child=subprocess.Popen([sys.executable,'-B','-m',*arguments],cwd=ROOT,stdin=subprocess.DEVNULL,stdout=output,stderr=output,start_new_session=True)
            children.append((kind,child))
    global _expected_children
    _expected_children={role:child.pid for role,child in children if hasattr(child,'pid')}
    startup_deadline=time.monotonic()+90
    while time.monotonic()<startup_deadline:
        if any(child.poll() is not None for _,child in children):raise SystemExit('服务启动未完成，请查看work/agent-services中的对应日志。')
        loaded=runtime_ready(_expected_children) if args.summary_only else capture_ready([c.pid for _,c in children]) if args.capture_only else ready(args.api_only)
        if loaded:
            print('汇总服务当前版本及心跳已核验；其他服务保持原样。' if args.summary_only else '数据同步调度服务当前版本及心跳已核验；其他服务保持原样。' if args.capture_only else 'API当前版本及新接口已核验；其他后台服务未重载。' if args.api_only else 'API及Agent、汇总后台当前版本已核验；订单／财务捕获服务未重载。');return
        time.sleep(.25)
    raise SystemExit('启动核验超时；新服务可能已经启动，请先检查work/agent-services中的日志及服务心跳，不要连续重复重启。')


if __name__=='__main__':main()
