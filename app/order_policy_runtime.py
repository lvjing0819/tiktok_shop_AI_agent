"""Scoped policy versions and acknowledgements from the actual order consumer."""
import os
import time
from sqlalchemy import select
from app import store, completion_review as cr

CONSUMER='order-capture-policy-v4-common'
ALL='ALL'


def legacy_policy_id(shop_id):return cr.checksum(['order_update_policy',shop_id])

def policy_id(shop_id=None,*,workspace='default'):
    return cr.checksum(['order_update_policy','workspace-common'] if workspace=='default' else ['order_update_policy','workspace-common',workspace])

def runtime_id(shop_id,*,workspace='default'):
    return cr.checksum(['common_order_policy_runtime',shop_id] if workspace=='default' else ['common_order_policy_runtime',workspace,shop_id])


def version(policy):
    value={'workspace':policy.get('workspace','default'),'scope':'workspace_all_shops','shop_id':ALL,'fields':sorted(set(policy.get('fields',[]))),'revision':policy.get('revision',0)}
    if policy.get('rules'):value['rules']=sorted(policy['rules'],key=lambda r:r['id'])
    return cr.checksum(value)


def save_policy(conn,workspace,shop_id,fields,decision,rules=None):
    old=store.get(policy_id(workspace=workspace),'order_update_policy',workspace,conn) or {'id':policy_id(workspace=workspace),'shop_id':ALL,'scope':'workspace','fields':[]}
    fields=sorted(set(fields))
    if not set(fields)<={'collection_due_time'}:raise ValueError('规则字段不受支持')
    from app.field_rules import validate
    definitions=sorted(old.get('rules',[]) if rules is None else rules,key=lambda r:r['id'])
    for rule in definitions:validate(rule)
    if len({r['id'] for r in definitions})!=len(definitions):raise ValueError('规则标识重复')
    for index,rule in enumerate(definitions):
        for other in definitions[:index]:
            if rule['table']==other['table'] and set(rule['fields'])&set(other['fields']):raise ValueError('同一字段存在不同公共规则，请先确认保留哪条；未覆盖现有规则')
    if fields==sorted(old.get('fields',[])) and definitions==sorted(old.get('rules',[]),key=lambda r:r['id']) and old.get('version'):return old
    new={**old,'shop_id':ALL,'scope':'workspace','origin_shop_id':shop_id,'workspace':workspace,'fields':fields,'rules':definitions,'revision':old.get('revision',0)+1,'updated_at':time.time(),'request_id':decision}
    new['version']=version(new)
    store.put(conn,'order_policy_version',{'id':cr.checksum([new['id'],new['version']]),**{k:v for k,v in new.items() if k!='id'}},workspace)
    store.put(conn,'order_update_policy',new,workspace)
    return new


def acknowledge(workspace,shop_id):
    """Called only on entering a real sync run, never by notification verification."""
    from app import order_capture as orders
    if not store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace):return
    with store.db(write=True) as conn:
        policy=store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn)
        if not policy:return
        from app.field_rules import effective
        from app.order_evidence import capability_values,VERSION,REGISTRY
        try:
            definitions=effective(policy);okay=True
            for rule in definitions:
                after=capability_values(rule)
                before={k:v for k,v in after.items() if k not in rule['fields']}
                sample=None
                if rule['mode']=='matched_cancellation':
                    sample={'id':'1','cancel_reason':'测试','cancel_time':123,'cancellation_initiator':'BUYER','status':'CANCELLED',
                            'line_items':[{'id':'2','sku_id':'3','cancel_reason':'测试','cancel_user':'BUYER'}]}
                    after=sample if rule['table']==orders.headers.name else sample['line_items'][0]
                    before={k:v for k,v in after.items() if k not in rule['fields']}
                okay=okay and orders.changes_allowed(rule['table'],before,after,rule['fields'],workspace,shop_id,conn=conn,order=sample)
            okay=okay and not orders.changes_allowed(orders.headers.name,{'tracking_number':'A'},{'tracking_number':'B'},['tracking_number'],workspace,shop_id,conn=conn)
        except ValueError:okay=False
        store.put(conn,'order_policy_runtime',{'id':runtime_id(shop_id,workspace=workspace),'shop_id':shop_id,'scope':'workspace',
            'version':policy.get('version') or version(policy),'loaded':okay,'consumer':CONSUMER,'pid':os.getpid(),
            'loaded_at':time.time(),'check_version':VERSION,'check_revision':cr.checksum(REGISTRY),'check_type':'synthetic_capability_test','business_evidence':False},workspace)


def rule_status(conn,workspace,shop_id,target_version):
    policy=store.get(policy_id(workspace=workspace),'order_update_policy',workspace,conn) or {}
    if (policy.get('version') or version(policy))!=target_version:return 'conflict'
    import json
    targets={json.loads(p).get('shop_id') for p, in conn.execute(select(store.records.c.payload).where(
        store.records.c.kind=='capture_schedule',store.records.c.shop==workspace)) if json.loads(p).get('kind')=='orders' and json.loads(p).get('enabled')}
    if not targets:targets={shop_id} if shop_id!=ALL else set()
    if not targets:return 'waiting'
    for sid in targets:
        ack=store.get(runtime_id(sid,workspace=workspace),'order_policy_runtime',workspace,conn) or {}
        from app.order_evidence import REGISTRY
        if ack.get('version')!=target_version or ack.get('consumer')!=CONSUMER or ack.get('check_revision')!=cr.checksum(REGISTRY):return 'waiting'
        if not ack.get('loaded'):return 'failed'
    return 'loaded'


def register_hit(conn,workspace,shop_id,order_id,fields,table=None,before=None,after=None,order=None):
    policy=store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}
    from app.field_rules import permitted
    from app.field_catalog import ORDER
    hits=permitted(policy,table or ORDER,before or {},after or {},fields,order)
    if not hits:return
    from uuid import uuid4
    first_id=cr.checksum([policy_id(shop_id,workspace=workspace),policy.get('version') or version(policy)])
    if not store.get(first_id,'order_rule_first_hit',workspace,conn):
        store.put(conn,'order_rule_first_hit',{'id':first_id,'shop_id':shop_id,'order_id':order_id,'version':policy.get('version') or version(policy),'hit_at':time.time(),'fields':sorted(hits)},workspace)
    store.put(conn,'order_rule_hit',{'id':str(uuid4()),'shop_id':shop_id,'order_id':order_id,
        'fields':sorted(hits),'version':policy.get('version') or version(policy),'hit_at':time.time(),'consumer':CONSUMER},workspace)


def listing(workspace):
    from app.field_rules import effective,describe
    from app.field_catalog import names_scope
    with names_scope(workspace):return _listing(workspace,effective,describe)

def _listing(workspace,effective,describe):
    rows=[]
    for p in [r for r in store.list_records('order_update_policy',workspace) if r['id']==policy_id(workspace=workspace)]:
        with store.db() as conn:state=rule_status(conn,workspace,p['shop_id'],p.get('version') or version(p))
        hits=[r for r in store.list_records('order_rule_hit',workspace) if r.get('version')==(p.get('version') or version(p))]
        rows.append({'id':p['id'],'shop_id':p['shop_id'],'workspace':workspace,'table':'platform_order_headers_v1',
            'scope':'workspace','fields':sorted(set(p.get('fields',[]))|{f for r in p.get('rules',[]) for f in r['fields']}),'rules':p.get('rules',[]),'rules_display':[{**r,**describe(r),'workspace':workspace,'shop_id':p['shop_id']} for r in effective(p)],'version':p.get('version') or version(p),'revision':p.get('revision',0),
            'history':sorted([{**{k:r.get(k) for k in ('version','revision','fields','rules','updated_at','request_id')},'rules_display':[{**definition,**describe(definition),'workspace':workspace,'shop_id':p['shop_id']} for definition in effective(r)]} for r in store.list_records('order_policy_version',workspace) if r.get('scope')=='workspace'],key=lambda r:r.get('revision') or 0),'runtime_status':state,'hit_count':len(hits),'last_hit_at':max((h['hit_at'] for h in hits),default=None)})
    return {'items':rows,'scope':'workspace','protocol':'common-evidence-v1','candidates':[{**r,'display':{**describe(r['definition']),'id':r['definition']['id'],'tables':[r['definition']['table']],'fields':r['definition']['fields'],'workspace':workspace,'shop_id':ALL,'scope':'workspace'}} for r in store.list_records('order_policy_candidate',workspace)]}


def disable(workspace,key,expected):
    with store.db(write=True) as conn:
        p=store.get(key,'order_update_policy',workspace,conn)
        if not p or p['id']!=policy_id(workspace=workspace):raise LookupError('公共规则不存在；旧店铺规则仅供历史查阅')
        if (p.get('version') or version(p))!=expected:raise ValueError('规则版本已变化，请刷新')
        save_policy(conn,workspace,p['shop_id'],[],'user-disable',rules=[])
        for payload, in conn.execute(select(store.records.c.payload).where(store.records.c.kind=='capture_schedule',store.records.c.shop==workspace)):
            import json
            cfg=json.loads(payload)
            if cfg.get('kind')=='orders' and cfg.get('enabled'):
                cfg['next_at']=min(cfg.get('next_at',time.time()),time.time());store.put(conn,'capture_schedule',cfg,workspace)
    return {'message':'停用要求已保存，等待同步程序确认加载新版本。'}


def bootstrap_common(conn,workspace):
    """Preserve local histories without silently broadening them to other shops."""
    if store.get(policy_id(workspace=workspace),'order_update_policy',workspace,conn):return
    import json
    from app.field_rules import effective
    legacy=[json.loads(p) for p, in conn.execute(select(store.records.c.payload).where(
        store.records.c.kind=='order_update_policy',store.records.c.shop==workspace))]
    candidates={}
    for policy in legacy:
        store.put(conn,'order_policy_scope_history',{'id':cr.checksum(['local-policy-archive',policy['id']] if workspace=='default' else ['local-policy-archive',workspace,policy['id']]),
            'original_policy':policy,'archived_at':time.time(),'active_in_common_scope':False},workspace)
        for rule in effective(policy):
            identity=cr.checksum(['common-candidate',rule] if workspace=='default' else ['common-candidate',workspace,rule]);entry=candidates.setdefault(identity,{
                'id':identity,'definition':rule,'status':'pending','scope':'workspace','origin_shops':[]})
            if policy.get('shop_id') not in entry['origin_shops']:entry['origin_shops'].append(policy.get('shop_id'))
    for candidate in candidates.values():store.put(conn,'order_policy_candidate',candidate,workspace)
    common=save_policy(conn,workspace,ALL,[],'common-scope-migration',rules=[])
    store.put(conn,'order_policy_scope_migration',{'id':policy_id(workspace=workspace),'status':'common_baseline',
        'candidate_count':len(candidates),'legacy_policy_count':len(legacy),'version':common['version'],
        'created_at':time.time()},workspace)


def adopt_candidates(workspace,expected,identities):
    """Explicit confirmation publishes exact candidates to the common scope."""
    from app.field_rules import validate,effective
    import json
    if not identities or len(set(identities))!=len(identities):raise ValueError('请选择不重复的公共候选规则')
    with store.db(write=True) as conn:
        policy=store.get(policy_id(workspace=workspace),'order_update_policy',workspace,conn)
        if not policy or policy.get('version')!=expected:raise ValueError('公共规则版本已变化，请刷新后重新确认')
        selected=[];definitions={r['id']:r for r in effective(policy)}
        for identity in identities:
            candidate=store.get(identity,'order_policy_candidate',workspace,conn)
            if not candidate or candidate.get('status')!='pending':raise ValueError('候选规则已变化，请刷新')
            rule=validate(candidate['definition'])
            if rule['id'] in definitions and definitions[rule['id']]!=rule:raise ValueError('规则标识存在不同定义，需要先确认冲突')
            for existing in definitions.values():
                if existing['id']!=rule['id'] and existing['table']==rule['table'] and set(existing['fields'])&set(rule['fields']):raise ValueError('同一字段已有不同规则，请先确认保留哪条')
            definitions[rule['id']]=rule;selected.append(candidate)
        saved=save_policy(conn,workspace,ALL,policy.get('fields',[]),'explicit-common-candidate-adoption',rules=list(definitions.values()))
        for candidate in selected:
            candidate.update(status='adopted',adopted_version=saved['version'],adopted_at=time.time())
            store.put(conn,'order_policy_candidate',candidate,workspace)
        for payload, in conn.execute(select(store.records.c.payload).where(store.records.c.kind=='capture_schedule',store.records.c.shop==workspace)):
            cfg=json.loads(payload)
            if cfg.get('kind')=='orders' and cfg.get('enabled'):
                cfg['next_at']=min(cfg.get('next_at',time.time()),time.time());store.put(conn,'capture_schedule',cfg,workspace)
    return {'message':'所选规则已保存为全部国家及店铺共用；等待各同步程序确认加载。','version':saved['version'],'scope':'workspace','loaded':False}
