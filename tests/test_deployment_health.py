import io
import json
import pytest
from types import SimpleNamespace
from scripts import reload_agent_tools as reload,run
from app import runtime_health as health


def test_old_api_with_old_routes_does_not_pass_release_verification(monkeypatch):
    monkeypatch.setattr(reload,'_expected_children',{})
    monkeypatch.setattr(health,'disk_release',lambda:'new-release')
    monkeypatch.setattr(reload,'urlopen',lambda *a,**k:io.BytesIO(json.dumps({'loaded_release':'old-release','expected_release':'new-release'}).encode()))
    assert not reload.ready(api_only=True)


def test_summary_only_reload_leaves_api_workers_and_capture_untouched(tmp_path,monkeypatch):
    monkeypatch.setattr(reload,'ROOT',tmp_path)
    monkeypatch.setattr(reload.sys,'argv',['reload','--summary-only'])
    monkeypatch.setattr(reload,'load_dotenv',lambda *a:None)
    monkeypatch.setattr(reload,'host_processes',lambda **kw:[(101,'api'),(102,'worker'),(103,'affiliate'),(104,'capture'),(106,'summary')])
    monkeypatch.setattr(reload,'require_idle',lambda:pytest.fail('local summary reload must not block on unrelated agent work'))
    stopped=set();signals=[];started=[]
    def kill(pid,sig):
        if pid in stopped:raise ProcessLookupError()
        signals.append((pid,sig))
        if sig==reload.signal.SIGTERM:stopped.add(pid)
    monkeypatch.setattr(reload.os,'kill',kill)
    monkeypatch.setattr(reload.subprocess,'Popen',lambda args,**kw:started.append(args) or SimpleNamespace(pid=206,poll=lambda:None))
    monkeypatch.setattr(reload,'runtime_ready',lambda expected:expected=={'summary':206})
    reload.main()
    assert all(pid==106 for pid,sig in signals)
    assert len(started)==1 and started[0][-1]=='app.summary_supervisor'


def test_launcher_health_requires_each_expected_process_not_just_one_api(monkeypatch):
    value={'loaded_release':'release','expected_release':'release','components':[
        {'role':'api','ready':True,'instances':[{'pid':101}]},
        {'role':'summary','ready':False,'instances':[]}]}
    monkeypatch.setattr(run,'urlopen',lambda *a,**kw:io.BytesIO(json.dumps(value).encode()))
    assert not run.healthy('8000','release',{'api':101,'summary':102})
    value['components'][1].update(ready=True,instances=[{'pid':102}])
    assert run.healthy('8000','release',{'api':101,'summary':102})
    assert not run.healthy('8000','release',{'api':101,'summary':999})


def test_summary_service_is_a_fixed_known_service():
    assert reload.role('/project/.venv/bin/python -m app.summary_supervisor')=='summary'
    assert run.SERVICES['summary']==('app.summary_supervisor',)
    assert not reload.runtime_ready({})


def test_direct_script_resolves_project_app_before_installed_app(tmp_path):
    """Exercise a fresh interpreter, without pytest's project-path setup."""
    import os
    import subprocess
    import sys
    shadow=tmp_path/'app'
    shadow.mkdir()
    (shadow/'__init__.py').write_text("raise RuntimeError('wrong installed app imported')\n")
    script=reload.ROOT/'scripts'/'reload_agent_tools.py'
    code='''
import runpy,sys,time
sys.path[0]=sys.argv[2]
module=runpy.run_path(sys.argv[1],run_name='reload_test')
from app.runtime_health import disk_release
check=module['runtime_ready']
check.__globals__['capture_records']=lambda:[('service_runtime',{
    'role':'capture','pid':123,'release':disk_release(),'state':'running',
    'heartbeat_at':time.time()-1,'details':{'capture_kinds':['orders','finance','affiliate']}})]
assert check({'capture':123})
print('project app and capture verification passed')
'''
    result=subprocess.run([sys.executable,'-B','-c',code,str(script),str(script.parent)],
        cwd=tmp_path,env={**os.environ,'PYTHONPATH':str(tmp_path)},capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert 'capture verification passed' in result.stdout
