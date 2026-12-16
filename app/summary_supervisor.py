"""Own and restart only the fixed local summary processor, never business workers."""
import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
logger=logging.getLogger(__name__)


def stopped_child(pid):
    from sqlalchemy import select
    from app import store,runtime_health
    processors=set()
    with store.db(write=True) as conn:
        rows=conn.execute(select(store.records.c.payload).where(store.records.c.kind=='service_runtime',store.records.c.shop==runtime_health.SYSTEM)).all()
        for payload, in rows:
            row=json.loads(payload)
            if row.get('role')=='summary' and row.get('pid')==pid and row.get('details',{}).get('supervisor_pid')==os.getpid():
                processor=row.get('details',{}).get('processor_id')
                if processor:processors.add(processor)
                row.update(state='stopped',heartbeat_at=time.time());store.put(conn,'service_runtime',row,runtime_health.SYSTEM)
        leases=conn.execute(select(store.records.c.shop,store.records.c.payload).where(store.records.c.kind=='summary_service_lease')).all()
        for workspace,payload in leases:
            lease=json.loads(payload)
            if lease.get('owner') in processors:
                lease['until']=0;store.put(conn,'summary_service_lease',lease,workspace)


def main():
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env');os.chdir(ROOT)
    logging.basicConfig(level=logging.INFO)
    folder=Path(os.getenv('SUMMARY_SERVICE_DIR',str(ROOT/'work'/'summary-service'))).resolve();folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (folder/'supervisor.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        def stop(signum,frame):raise KeyboardInterrupt
        signal.signal(signal.SIGTERM,stop)
        child=None;attempts=[];logged=False
        try:
            while True:
                now=time.monotonic();attempts[:]=[v for v in attempts if now-v<60]
                if child is None and len(attempts)<3:
                    env={**os.environ,'SUMMARY_SUPERVISOR_PID':str(os.getpid())}
                    child=subprocess.Popen([sys.executable,'-m','app.summary_service'],cwd=ROOT,env=env,stdin=subprocess.DEVNULL)
                    attempts.append(now);logged=False
                if child is not None and child.poll() is not None:
                    try:stopped_child(child.pid)
                    except Exception:logger.warning('summary_exit_receipt_pending')
                    logger.warning('summary_processor_exited code=%s; queue retained',child.returncode)
                    child=None
                if child is None and len(attempts)>=3 and not logged:
                    logger.warning('summary_restart_backoff: 3 attempts in 60 seconds; original data untouched');logged=True
                time.sleep(1)
        except KeyboardInterrupt:pass
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
                try:child.wait(timeout=15)
                except subprocess.TimeoutExpired:child.kill();child.wait()
                try:stopped_child(child.pid)
                except Exception:logger.warning('summary_exit_receipt_pending')

if __name__=='__main__':main()
