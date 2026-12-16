"""Durable, approved all-shop atomic migration. Data and real runtime proofs remain mandatory."""
import time
from app import store,order_ledger as raw,affiliate_orders as affiliate,order_financial_summary as summary


def request(workspace,shop_id):
    identity=raw.digest([workspace,shop_id,'dashboard_new_sources'])
    with store.db(write=True) as conn:
        old=store.get(identity,'dashboard_source_migration',workspace,conn)
        if old:return old
        plan={'id':identity,'shop_id':shop_id,'status':'requested','requested_at':time.time(),
            'targets':['orders','finance','affiliate'],'affiliate_policy':affiliate.POLICY,'summary_policy':summary.POLICY,
            'sources':{'affiliate':'requested','orders_finance':'requested'}}
        store.put(conn,'dashboard_source_migration',plan,workspace)
    return plan


def on_api(workspace):
    """Called by the executing HTTP route, never by a CLI pretending to be that API."""
    from app import runtime_health
    if runtime_health.LOADED_RELEASE!=runtime_health.disk_release():return store.list_records('dashboard_source_migration',workspace)
    plans=store.list_records('dashboard_source_migration',workspace);changed=False
    for plan in plans:
        sid=plan['shop_id'];identity=raw.digest([workspace,sid,'dashboard_api'])
        prior=store.get(identity,'dashboard_consumer',workspace) or {}
        if prior.get('affiliate_policy')!=affiliate.POLICY or prior.get('summary_policy')!=summary.POLICY or prior.get('loaded_at',0)<plan['requested_at'] or prior.get('api_release')!=runtime_health.LOADED_RELEASE:
            store.save({'id':identity,'shop_id':sid,'component':'analytics_api','affiliate_policy':affiliate.POLICY,
                'summary_policy':summary.POLICY,'api_release':runtime_health.LOADED_RELEASE,'loaded_at':time.time()},'dashboard_consumer',workspace)
            summary.acknowledge(workspace,sid,'analytics_api');changed=True
    return reconcile(workspace,force=changed)


def _plans(workspace,conn=None):
    if conn is None:return store.list_records('dashboard_source_migration',workspace)
    import json
    from sqlalchemy import select
    return [json.loads(p) for p, in conn.execute(select(store.records.c.payload).where(
        store.records.c.kind=='dashboard_source_migration',store.records.c.shop==workspace))]


def _group_check(workspace,plans,targets,conn=None):
    from app.runtime_health import disk_release
    expected=disk_release();reports={};failures=[]
    actual={p['shop_id'] for p in plans}
    if actual!=targets:failures.append({'code':'GROUP_TARGETS_INCOMPLETE','missing_shops':sorted(targets-actual),'unexpected_shops':sorted(actual-targets)})
    for plan in plans:
        sid=plan['shop_id'];proof=store.get(raw.digest([workspace,sid,'dashboard_api']),'dashboard_consumer',workspace,conn) or {}
        loaded=proof.get('loaded_at',0)>=plan['requested_at'] and proof.get('api_release')==expected
        reports[sid]={}
        for label,model,policy_name in (('affiliate',affiliate,'affiliate_policy'),('orders_finance',summary,'summary_policy')):
            report=model.readiness(workspace,sid,conn);reports[sid][label]=report
            reasons=list(report['blockers'])
            if not loaded or proof.get(policy_name)!=model.POLICY:reasons.append({'code':'API_RUNTIME_NOT_LOADED'})
            if reasons:failures.append({'shop_id':sid,'source':label,'reasons':reasons})
    return reports,failures


def _waiting(workspace,plans,failures):
    with store.db(write=True) as conn:
        current=_plans(workspace,conn)
        for plan in current:
            if plan.get('status')=='applied':continue
            own={r['source']:r['reasons'] for r in failures if r.get('shop_id')==plan['shop_id']}
            plan.update(status='waiting',mode='workspace_atomic',blockers=own,group_blockers=failures,checked_at=time.time())
            store.put(conn,'dashboard_source_migration',plan,workspace)
    return _plans(workspace)


def reconcile(workspace,force=False):
    """All shops and both source families commit together, or none do."""
    from app.analytics_sources import shops
    plans=_plans(workspace)
    if not plans:return []
    targets={s['id'] for s in shops(workspace)}
    if {p['shop_id'] for p in plans}==targets and all(p.get('status')=='applied' for p in plans):return plans
    if not force and all(p.get('checked_at',0)>time.time()-30 for p in plans):return plans
    # Ordinary blocked checks stay outside the writer transaction. Only the
    # final one-off cutover takes the write lock and rechecks every proof.
    reports,failures=_group_check(workspace,plans,targets)
    if failures:return _waiting(workspace,plans,failures)
    with store.db(write=True) as conn:
        current=_plans(workspace,conn)
        targets={s['id'] for s in shops(workspace)}
        reports,failures=_group_check(workspace,current,targets,conn)
        if not failures:
            committed=time.time();batch=raw.digest([workspace,'all_dashboard_sources',committed])
            for plan in current:
                sid=plan['shop_id']
                affiliate._activate_verified(conn,workspace,sid,reports[sid]['affiliate'])
                summary._activate_verified(conn,workspace,sid,reports[sid]['orders_finance'])
                plan.update(status='applied',mode='workspace_atomic',sources={'affiliate':'applied','orders_finance':'applied'},
                    blockers={},group_blockers=[],checked_at=committed,applied_at=committed,batch_id=batch)
                store.put(conn,'dashboard_source_migration',plan,workspace)
            store.put(conn,'dashboard_cutover_batch',{'id':batch,'status':'applied','shops':sorted(targets),
                'sources':['orders','finance','affiliate'],'applied_at':committed},workspace)
    if failures:return _waiting(workspace,current,failures)
    return _plans(workspace)
