"""Start fixed project services and verify loaded releases before reporting ready."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request,urlopen

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
SERVICES={'api':('uvicorn','app.main:app','--host','127.0.0.1'),
    'summary':('app.summary_supervisor',),'worker':('app.worker',),'capture':('app.capture_scheduler',),'affiliate':('app.affiliate_worker',)}


def healthy(port,expected,pids):
    headers={'Authorization':'Bearer '+os.environ['APP_TOKEN']} if os.getenv('APP_TOKEN') else {}
    try:
        with urlopen(Request(f'http://127.0.0.1:{port}/api/system/runtime',headers=headers),timeout=2) as response:data=json.load(response)
        if data.get('loaded_release')!=expected or data.get('expected_release')!=expected:return False
        components={r['role']:r for r in data.get('components',[])}
        return all(components.get(role,{}).get('ready') and any(v.get('pid')==pid or role=='summary' and v.get('supervisor_pid')==pid for v in components[role]['instances']) for role,pid in pids.items())
    except Exception:return False


def main():
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env');os.chdir(ROOT)
    port=os.getenv('API_PORT','8000')
    if not port.isdigit() or not 1<=int(port)<=65535:raise SystemExit('API_PORT必须是1到65535之间的端口号')
    with socket.socket() as probe:
        if probe.connect_ex(('127.0.0.1',int(port)))==0:raise SystemExit('指定端口已有服务；请使用安全重载脚本，不启动重复后台。')
    from app.runtime_health import disk_release
    expected=disk_release();children={};restart_times=[];reported=set();verified=False
    def launch(role):
        args=SERVICES[role]+(('--port',port) if role=='api' else ())
        child=subprocess.Popen([sys.executable,'-m',*args],cwd=ROOT)
        children[role]=child;return child
    try:
        for role in SERVICES:launch(role)
        deadline=time.monotonic()+90
        while True:
            for role,child in list(children.items()):
                if child.poll() is None:continue
                if role=='summary':
                    restart_times[:]=[v for v in restart_times if time.monotonic()-v<60]
                    if len(restart_times)<3:
                        restart_times.append(time.monotonic());launch('summary');continue
                if role not in reported:
                    print(role+'服务已退出，其他业务服务继续运行；请核查通知和日志。',flush=True);reported.add(role)
            pids={r:c.pid for r,c in children.items()}
            if not verified and healthy(port,expected,pids):
                print(f'工作台地址：http://127.0.0.1:{port}；所有服务版本及心跳已核验。',flush=True);verified=True
            elif not verified and time.monotonic()>deadline:
                print('启动验收未通过，未标记部署成功；保留已运行服务，请检查版本、心跳和日志。',flush=True)
                deadline=time.monotonic()+90
            if not any(c.poll() is None for c in children.values()):raise SystemExit('所有服务均已退出，请检查日志。')
            time.sleep(1)
    except KeyboardInterrupt:pass
    finally:
        # Only children created by THIS launcher, never unrelated invitation runs.
        for child in children.values():
            if child.poll() is None:child.terminate()
        for child in children.values():
            try:child.wait(timeout=10)
            except subprocess.TimeoutExpired:child.kill();child.wait()

if __name__=='__main__':main()
