"""Start missing services. Optional version refresh uses the project idle checks."""
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / '.env')
from app import runtime_health
from scripts.run import SERVICES


def check_pending_migration(url, headers):
    """Resume only an existing approved workspace migration via the live API."""
    def read(path):
        with urlopen(Request(url+'/api/'+path,headers=headers),timeout=75) as response:
            return json.load(response)
    plans=read('analytics/data-sources')['migrations']
    if not plans or all(p.get('status')=='applied' for p in plans):
        return
    runtime=read('system/runtime')
    if not runtime['ready'] or any(len(c['instances'])!=1 for c in runtime['components']):
        print('看板切换等待服务版本核验。')
        return
    policy=read('database/rules').get('database_update_rules',{})
    if not policy.get('registered') or not policy.get('loaded'):
        print('看板切换等待数据库规则加载。')
        return
    shops={s['id'] for s in read('analytics/shops')['shops']}
    if {p['shop_id'] for p in plans}!=shops:
        print('看板切换等待全部店铺就绪。')
        return
    read('analytics/data-source-runtime')
    saved=read('analytics/data-sources')['migrations']
    if ({p['shop_id'] for p in saved}==shops and all(p.get('status')=='applied' and p.get('batch_id') for p in saved)
            and len({p['batch_id'] for p in saved})==1):
        print('全部店铺看板已同批切换，来源配置已回读。')
    else:
        print('看板仍在等待同步核验，后台将继续检查。')


def main():
    port = int(os.environ.get('API_PORT', '8000'))
    url = f'http://127.0.0.1:{port}'
    folder = ROOT / 'work' / 'agent-services'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (ROOT / 'frontend/dist/index.html').is_file():
        raise SystemExit('缺少前端构建，请先运行项目的 start.sh 初始化。')
    with (folder / 'start.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        def components():
            return {r['role']:r for r in runtime_health.status('default')['components']}
        current=components()
        with socket.socket() as probe:
            probe.settimeout(2)
            occupied=probe.connect_ex(('127.0.0.1',port))==0
        if occupied and not current['api']['instances']:
            raise SystemExit(f'端口 {port} 已占用，无法确认是本项目。未启动重复服务。')
        if '--reload-stale' in sys.argv:
            outdated={role for role,info in current.items() if info['state']=='outdated'}
            modes=[]
            if outdated & {'api','worker','affiliate'}:
                modes.append([])
            elif 'summary' in outdated:
                modes.append(['--summary-only'])
            if 'capture' in outdated:
                modes.append(['--capture-only'])
            for mode in modes:
                command=[sys.executable,'-B','scripts/reload_agent_tools.py',*mode]
                if subprocess.run(command+['--check']).returncode:
                    raise SystemExit('未通过空闲或进程核查，未执行重载。')
            for mode in modes:
                if subprocess.run([sys.executable,'-B','scripts/reload_agent_tools.py',*mode]).returncode:
                    raise SystemExit('安全重载未完成，请检查上方提示。')
            current=components()
        children={}
        for role,args in SERVICES.items():
            if current[role]['instances']:
                print('复用',role,flush=True)
                continue
            params=(*args,'--port',str(port)) if role=='api' else args
            fd=os.open(folder/(role+'.log'),os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
            with os.fdopen(fd,'ab') as out:
                children[role]=subprocess.Popen([sys.executable,'-B','-m',*params],
                    cwd=ROOT,stdin=subprocess.DEVNULL,stdout=out,stderr=out,start_new_session=True)
            print('启动',role,children[role].pid,flush=True)
        headers={'Authorization':'Bearer '+os.environ['APP_TOKEN']} if os.getenv('APP_TOKEN') else {}
        for _ in range(60):
            failed=[r for r,p in children.items() if p.poll() is not None]
            if failed:raise SystemExit(f'服务退出 {failed}，请查看 {folder}')
            current=components()
            if all(r['instances'] for r in current.values()):
                try:
                    for path in ('/api/system/runtime','/'):
                        with urlopen(Request(url+path,headers=headers),timeout=3) as res:
                            if res.status!=200:raise OSError
                    break
                except OSError:pass
            time.sleep(1)
        else:raise SystemExit(f'未完成启动核验，请查看 {folder}')
        print('A-Brain',url+'/',flush=True)
        stale=[role for role,v in current.items() if not v['ready']]
        if stale:print('服务在线但版本未全部匹配，需空闲时安全重载',', '.join(stale))
        if not stale:
            try:check_pending_migration(url,headers)
            except (OSError,ValueError,KeyError,TypeError):
                print('暂时无法核验看板迁移，请查看看板数据来源。')
        if '--open' in sys.argv:subprocess.run(['open',url+'/'],check=False)


if __name__=='__main__':main()
