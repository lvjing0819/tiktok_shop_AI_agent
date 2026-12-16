import signal
import sqlite3
import json
import time
import pytest
from types import SimpleNamespace
from scripts import reload_agent_tools as reload


def test_api_only_reload_never_signals_background_workers(tmp_path,monkeypatch):
    monkeypatch.setattr(reload,'ROOT',tmp_path)
    monkeypatch.setattr(reload.sys,'argv',['reload','--api-only'])
    monkeypatch.setattr(reload,'load_dotenv',lambda *a:None)
    monkeypatch.setattr(reload,'host_processes',lambda **kw:[(101,'api'),(102,'worker'),(103,'affiliate')])
    monkeypatch.setattr(reload,'require_idle',lambda:None)
    monkeypatch.setattr(reload.subprocess,'run',lambda *a,**kw:SimpleNamespace(stdout='101\n'))
    stopped=set();signals=[];started=[]
    def kill(pid,sig):
        if pid in stopped:raise ProcessLookupError()
        signals.append((pid,sig))
        if sig==signal.SIGTERM:stopped.add(pid)
    monkeypatch.setattr(reload.os,'kill',kill)
    monkeypatch.setattr(reload.subprocess,'Popen',lambda args,**kw:started.append(args) or SimpleNamespace(poll=lambda:None))
    monkeypatch.setattr(reload,'ready',lambda api_only:api_only)
    reload.main()
    assert signals==[(101,0),(101,signal.SIGTERM)]
    assert len(started)==1 and 'uvicorn' in started[0]


def test_api_only_check_changes_no_process(tmp_path,monkeypatch):
    monkeypatch.setattr(reload,'ROOT',tmp_path)
    monkeypatch.setattr(reload.sys,'argv',['reload','--api-only','--check'])
    monkeypatch.setattr(reload,'load_dotenv',lambda *a:None)
    monkeypatch.setattr(reload,'host_processes',lambda **kw:[(101,'api'),(102,'worker')])
    monkeypatch.setattr(reload,'require_idle',lambda:None)
    monkeypatch.setattr(reload.subprocess,'run',lambda *a,**kw:SimpleNamespace(stdout='101\n'))
    monkeypatch.setattr(reload.os,'kill',lambda *a:(_ for _ in ()).throw(AssertionError('check sent signal')))
    reload.main()


@pytest.mark.parametrize('kind,value',[
    ('manual_completion_review',{'status':'running'}),
    ('session',{'busy_until':time.time()+3600}),
])
def test_reload_refuses_active_manual_review_or_conversation(tmp_path,monkeypatch,kind,value):
    path=tmp_path/'idle-check.sqlite'
    with sqlite3.connect(path) as conn:
        conn.execute('create table jobs_v2 (state text)')
        conn.execute('create table records_v2 (kind text,payload text)')
        conn.execute('insert into records_v2 values (?,?)',(kind,json.dumps(value)))
    monkeypatch.setenv('DATABASE_PATH',str(path));monkeypatch.delenv('DATABASE_URL',raising=False)
    with pytest.raises(SystemExit,match='排队或执行中的Agent任务'):
        reload.require_idle()


def test_api_only_inspects_listener_not_transient_or_background_processes(monkeypatch):
    seen=[]
    def run(args,**kwargs):
        if args[0]=='/usr/sbin/lsof':
            return SimpleNamespace(returncode=0,stdout='p101\np102\np103\n' if '-d' in args else '101\n',stderr='')
        seen.append(int(args[2]));assert args[2]=='101'
        return SimpleNamespace(returncode=0,stdout='1 /project/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000',stderr='')
    monkeypatch.setattr(reload.subprocess,'run',run)
    assert reload.host_processes(api_only=True)==[(101,'api')]
    assert seen==[101]


def test_disappeared_inspection_process_is_skipped(monkeypatch):
    def run(args,**kwargs):
        if args[0]=='/usr/sbin/lsof':return SimpleNamespace(returncode=0,stdout='p101\np102\n',stderr='')
        if args[2]=='101':return SimpleNamespace(returncode=1,stdout='',stderr='')
        return SimpleNamespace(returncode=0,stdout='1 /project/.venv/bin/python -m app.worker',stderr='')
    monkeypatch.setattr(reload.subprocess,'run',run)
    monkeypatch.setattr(reload.os,'kill',lambda *args:(_ for _ in ()).throw(ProcessLookupError()))
    assert reload.host_processes()==[(102,'worker')]


def test_failed_ps_for_a_live_process_stops_with_specific_diagnostic(monkeypatch):
    def run(args,**kwargs):
        return SimpleNamespace(returncode=0,stdout='p101\n',stderr='') if args[0]=='/usr/sbin/lsof' else SimpleNamespace(returncode=1,stdout='',stderr='denied')
    monkeypatch.setattr(reload.subprocess,'run',run)
    monkeypatch.setattr(reload.os,'kill',lambda *args:None)
    with pytest.raises(SystemExit,match='进程 101 失败.*进程仍存在'):
        reload.host_processes()


def test_capture_only_reload_targets_idle_scheduler_and_keeps_api_and_invites(tmp_path,monkeypatch):
    monkeypatch.setattr(reload,'ROOT',tmp_path)
    monkeypatch.setattr(reload.sys,'argv',['reload','--capture-only'])
    monkeypatch.setattr(reload,'load_dotenv',lambda *a:None)
    monkeypatch.setattr(reload,'host_processes',lambda **kw:[(101,'api'),(102,'worker'),(103,'affiliate'),(104,'capture')])
    monkeypatch.setattr(reload,'require_capture_idle',lambda:None)
    monkeypatch.setattr(reload,'require_idle',lambda:(_ for _ in ()).throw(AssertionError('inspected unrelated work')))
    monkeypatch.setattr(reload,'listening_pids',lambda:(_ for _ in ()).throw(AssertionError('inspected API listener')))
    stopped=set();signals=[];started=[]
    def kill(pid,sig):
        if pid in stopped:raise ProcessLookupError()
        signals.append((pid,sig))
        if sig==signal.SIGTERM:stopped.add(pid)
    monkeypatch.setattr(reload.os,'kill',kill)
    monkeypatch.setattr(reload.subprocess,'Popen',lambda args,**kw:started.append(args) or SimpleNamespace(pid=105,poll=lambda:None))
    monkeypatch.setattr(reload,'capture_ready',lambda pids:pids==[105])
    reload.main()
    assert signals==[(104,0),(104,signal.SIGTERM)]
    assert len(started)==1 and started[0][-1]=='app.capture_scheduler'


def test_capture_reload_refuses_active_sync_and_ignores_unrelated_agent_jobs(monkeypatch):
    monkeypatch.setattr(reload,'capture_records',lambda:[('capture_schedule',{'lease_until':time.time()+60})])
    with pytest.raises(SystemExit,match='同步仍在运行'):reload.require_capture_idle()
    monkeypatch.setattr(reload,'capture_records',lambda:[('capture_schedule',{'lease_until':0})])
    reload.require_capture_idle()
