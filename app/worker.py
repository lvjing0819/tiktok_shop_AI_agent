"""Run with python -m app.worker. Leases reclaim jobs after a worker crash."""
import json
import logging
import threading
import time
from dotenv import load_dotenv
from langgraph.types import Command
from app import store, model, business  # Register business tables before first DB access.
from app.checkpoints import saver
from app.workflow import build

load_dotenv()
logger = logging.getLogger(__name__)


def process_one():
    from app import manual_reviews
    if manual_reviews.process_one():
        return True
    job = store.claim()
    if not job:
        from app import harness, business_sync, analytics_sources, analytics_sync
        analytics_sync.tick()
        return harness.process_one() or analytics_sources.process_one() or business_sync.process_one()
    stop = threading.Event()
    def heartbeat():
        while not stop.wait(20):
            try:
                if not store.renew(job):
                    break
            except Exception:
                logger.warning('任务租约续期失败')
                break
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    t = store.get(job['id'], shop=job['shop'])
    from app import completion_review as cr
    # Legacy graph is explicitly a mock publication task, not a real Shop write.
    frozen=cr.brief('按已审批版本完成模拟上架，不进行真实发布','历史模拟上架任务',parameters={k:t[k] for k in ('id','version','product','target_margin') if k in t})
    t['review_brief']=frozen
    try:
        t['status'] = 'running'
        store.save(t, shop=job['shop'])
        with saver() as cp:
            graph = build(cp)
            config = {'configurable': {'thread_id': 'product:'+job['id']}}
            snapshot = graph.get_state(config)
            resume = json.loads(job['payload'])['resume']
            if snapshot.values:
                if not snapshot.next:
                    result = snapshot.values
                elif any(x.interrupts for x in snapshot.tasks):
                    result = graph.invoke(Command(resume=resume), config) if resume is not None else snapshot.values
                else:
                    result = graph.invoke(None, config)
            else:
                result = graph.invoke({'task': t}, config)
            t = result['task']
            t['review_brief']=frozen
            if t['status']=='published':
                checked=cr.review(frozen,{'legacy':{'data':{k:t[k] for k in ('listing_id','status','copy','price','materials','approved_version','version') if k in t},'evidence':[]}})
                t['completion_review']=checked
                if checked['verdict']!='passed':t['status']='review_failed'
                with store.db(write=True) as conn:cr.record(conn,job['shop'],'legacy:'+t['id'],checked,url='/?view=legacy')
            t.pop('error', None)
    except Exception as exc:
        t['status'] = 'failed'
        t['error'] = str(exc) if isinstance(exc, (model.ModelError, ValueError)) else '执行失败，请检查后台服务日志和配置'
        t['events'] = t['events'] + [t['error']]
    finally:
        stop.set()
        thread.join(timeout=1)
    store.finish(job, t)
    return True


def main():
    from app import runtime_health
    runtime_health.start('worker')
    import sys
    if '--once' in sys.argv:
        process_one()
        return
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    from app import conflict_assistant
    threading.Thread(target=conflict_assistant.run,daemon=True).start()
    def verify_audit_history():
        from app import audit_ledger
        while True:
            try:audit_ledger.monitor_once()
            except Exception:logger.error('审计完整性监测未完成，请检查审计状态')
            time.sleep(10)
    threading.Thread(target=verify_audit_history,daemon=True).start()
    def recover_sandboxes():
        import asyncio
        from app import sandbox
        while True:
            try:
                from app import sandbox_resources
                asyncio.run(sandbox_resources.watch_all())
            except Exception:logger.warning('沙箱资源监控暂未完成')
            try:asyncio.run(sandbox.recover_expired())
            except Exception:logger.warning('沙箱回收核对暂未完成')
            time.sleep(10)
    # Maintenance must not block order/financial synchronization when Docker is down.
    threading.Thread(target=recover_sandboxes,daemon=True).start()
    while True:
        try:
            from app import agent_maintenance
            agent_maintenance.tick()
            if not process_one():
                time.sleep(1)
        except Exception:
            logger.error('后台任务暂时不可用，稍后重试')
            time.sleep(3)


if __name__ == '__main__':
    main()
