"""Durable, workspace-scoped, read-only reviews of existing task deliveries.

No call to the business registry, gateway, execution graph or platform clients.
The API schedules the queued review after its response; the worker can recover
an unstarted job. An interrupted model call is not silently charged again.
"""
import time
from uuid import uuid4
from sqlalchemy import select
from app import store, harness, agent_state, agent_artifacts, execution_context
from app import completion_review as cr
from app.tool_registry import ExecutionError

KIND = 'manual_completion_review'
ACTIVE = {'queued', 'running'}


def fingerprint(run):
    return cr.checksum({'revision': run['revision'], 'plan_hash': run.get('plan_hash'),
                        'question': run['question'], 'plan': run['plan'],
                        'steps': {k: {f: v[f] for f in ('status', 'result', 'attempt_id', 'error') if f in v}
                                  for k, v in run['steps'].items()},
                        'final_delivery': run.get('final_delivery'),
                        'brief_hash': (run.get('review_brief') or {}).get('hash')})


def existing_brief(run):
    if run.get('review_brief'):
        return run['review_brief']
    value = cr.brief(run['question'], run['plan']['title'], steps=run['plan']['steps'],
                     parameters={'steps': run['plan']['steps']}, revision=run['revision'])
    value['origin'] = 'manual_existing_task'
    value['hash'] = cr.checksum({k: v for k, v in value.items() if k not in ('hash', 'created_at')})
    return value


def enqueue(workspace, key, revision, state_version):
    with store.db(write=True) as conn:
        run = harness.lock(conn, key, workspace)
        if run['revision'] != revision:
            raise ExecutionError('任务版本已变化，请刷新后审核')
        current = run.get('manual_review_request') or {}
        job = store.get(current.get('id', ''), KIND, workspace, conn)
        # A double click or a repeated HTTP request attaches to the same review.
        if job and job['status'] in ACTIVE and job['revision'] == revision:
            return run, job['id']
        agent_state.check_edit(run, state_version)
        if not run.get('question') or not run.get('plan'):
            raise ExecutionError('任务原始描述或计划缺失，无法建立审核依据')
        run['review_brief'] = existing_brief(run)
        if not cr.valid_brief(run['review_brief']):
            raise ExecutionError('审核单校验失败，不能覆盖原始依据')
        key_job, now = str(uuid4()), time.time()
        request = {'id': key_job, 'status': 'queued', 'created_at': now, 'updated_at': now}
        run['manual_review_request'] = request
        job = {**request, 'run_id': key, 'revision': revision,
               'snapshot_hash': fingerprint(run), 'lease_until': 0,
               'owner': None, 'model_calls': 0, 'reported_tokens': 0}
        harness.timeline(run, 'manual_review_requested', review_job_id=key_job,
                         brief_hash=run['review_brief']['hash'])
        agent_state.save(conn, run, workspace)
        # State saving may normalize legacy inline results into artifact refs.
        # Freeze the committed representation, never the pre-normalized form.
        job['snapshot_hash'] = fingerprint(run)
        store.put(conn, KIND, job, workspace)
        return run, key_job


def claim(workspace, key):
    with store.db(write=True) as conn:
        job = store.get(key, KIND, workspace, conn)
        if not job or job['status'] not in ACTIVE:
            return None
        if job['status'] == 'running' and job['lease_until'] > time.time():
            return None
        job.update(status='running', owner=str(uuid4()), lease_until=time.time() + 120)
        store.put(conn, KIND, job, workspace)
        return job


class ReviewScope:
    def __init__(self, workspace, job):
        self.workspace, self.job = workspace, job

    def update(self, **fields):
        with store.db(write=True) as conn:
            job = store.get(self.job['id'], KIND, self.workspace, conn)
            if not job or job['owner'] != self.job['owner'] or job['lease_until'] < time.time():
                raise ExecutionError('审核执行权或时间预算已失效')
            job.update(fields)
            store.put(conn, KIND, job, self.workspace)

    def model_start(self, max_tokens):
        with store.db(write=True) as conn:
            job = store.get(self.job['id'], KIND, self.workspace, conn)
            if not job or job['owner'] != self.job['owner'] or job['lease_until'] < time.time() or job['model_calls']:
                raise ExecutionError('本次手动审核最多调用一次模型')
            job['model_calls'] = 1
            store.put(conn, KIND, job, self.workspace)
        return min(max_tokens, 2000)

    def model_end(self, usage):
        count = usage.get('total_tokens') if isinstance(usage, dict) else None
        self.update(reported_tokens=count if type(count) is int and count >= 0 else None)

    def remote_call(self, name):
        raise ExecutionError('审核 Agent 不得执行业务或平台请求')


def inspect(run):
    """Load only persisted, checksum-verified artifacts belonging to this task."""
    deliveries, missing = {}, []
    for spec in run['plan']['steps']:
        state = run['steps'].get(spec['id'], {})
        result = state.get('result')
        if result:
            try:
                loaded = agent_artifacts.load(result, run['workspace'])
                if loaded.get('data') or loaded.get('evidence'):
                    deliveries[spec['id']] = loaded
            except ExecutionError:
                missing.append(spec['id'])
    frozen = run['review_brief']
    if missing:
        return cr.outcome(frozen, 'insufficient_evidence', '部分交付物已过期、缺失或校验失败，不能确认目标完成。'), deliveries
    if not deliveries:
        checks = [{'criterion_id': c['id'], 'verdict': 'not_met',
                   'reason': '当前任务没有可核实的交付数据或接口证据。', 'evidence_refs': []}
                  for c in frozen['criteria']]
        return cr.outcome(frozen, 'not_met', '当前任务尚无可核实的交付结果，目标未完成；本次审核没有重新执行任务。', checks=checks), deliveries
    return None, deliveries


def process(workspace, key):
    job = claim(workspace, key)
    if not job:
        return False
    try:
        run = harness.get(job['run_id'], workspace)
    except LookupError:
        return finish(workspace, job, None)
    if fingerprint(run) != job['snapshot_hash']:
        return finish(workspace, job, None)
    report = None
    try:
        if job['model_calls']:
            report = cr.outcome(run['review_brief'], 'unavailable', '上一次审核调用中断，未自动再次调用模型；可手动重新审核。')
        else:
            report, deliveries = inspect(run)
            if report is None:
                token = execution_context.observer.set(ReviewScope(workspace, job))
                thinking = execution_context.thinking.set(False)
                try:
                    report = cr.review(run['review_brief'], deliveries, answer=run.get('final_delivery'))
                finally:
                    execution_context.observer.reset(token)
                    execution_context.thinking.reset(thinking)
    except Exception:
        report = cr.outcome(run['review_brief'], 'unavailable', '审核服务暂未完成；未重新执行任务，可稍后手动重新审核。')
    return finish(workspace, job, report)


def finish(workspace, job, report):
    with store.db(write=True) as conn:
        current_job = store.get(job['id'], KIND, workspace, conn)
        if not current_job or current_job['owner'] != job['owner']:
            return False
        try:
            run = harness.lock(conn, job['run_id'], workspace)
        except LookupError:
            current_job.update(status='orphaned', finished_at=time.time(), lease_until=0)
            store.put(conn, KIND, current_job, workspace)
            return True
        same = fingerprint(run) == job['snapshot_hash'] and (run.get('manual_review_request') or {}).get('id') == job['id']
        stale = report is None or not same
        status = 'stale' if stale else 'completed'
        current_job.update(status=status, finished_at=time.time(), lease_until=0)
        if report and not stale:
            current_job['review_id'] = report['id']
            run['completion_review'] = report
            cr.record(conn, workspace, run['id'] + ':manual', report,
                      run_id=run['id'], url='/?view=operations&run=' + run['id'])
        store.put(conn, KIND, current_job, workspace)
        if (run.get('manual_review_request') or {}).get('id') == job['id']:
            run['manual_review_request'].update(status=status, updated_at=time.time())
            harness.timeline(run, 'manual_review_finished', review_job_id=job['id'],
                             verdict=report['verdict'] if report and not stale else 'stale')
            agent_state.save(conn, run, workspace)
    return True


def process_one():
    with store.db() as conn:
        rows = conn.execute(select(store.records.c.shop, store.records.c.payload)
                            .where(store.records.c.kind == KIND)).all()
    import json
    for workspace, payload in rows:
        job = json.loads(payload)
        if job['status'] == 'queued' or (job['status'] == 'running' and job['lease_until'] < time.time()):
            return process(workspace, job['id'])
    return False
