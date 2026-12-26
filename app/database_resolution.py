"""Evidence-bound, one-order notification resolution. No SQL supplied by users/models."""
import time, asyncio
from app import conflict_domains as domains, conflict_assistant as assistant
from uuid import uuid4
from sqlalchemy import select, update
from app import store, order_capture as orders, order_ledger as raw,field_catalog

KINDS = ('summary_sync_alert', 'service_health_alert', 'affiliate_order_decision', 'order_capture', 'capture_sync_alert', 'financial_decision', 'agent_notification')


def source_hash(value):
    from app import completion_review as cr
    snapshot={k:value[k] for k in ('id','status','code','business_key','changed_fields',
        'review_id','message','detail','shop_id','table') if k in value}
    if value.get('sealed_evidence'):
        try:snapshot['evidence_digest']=cr.checksum(raw.unseal(value['sealed_evidence']))
        except Exception:snapshot['evidence_digest']=cr.checksum(value['sealed_evidence'])
    if value.get('sealed_context'):
        try:snapshot['full_context']=cr.checksum({k:v for k,v in raw.unseal(value['sealed_context']).items() if k!='captured_at'})
        except Exception:snapshot['full_context']=cr.checksum(value['sealed_context'])
    if value.get('sealed_conflict'):
        try:snapshot['evidence']=cr.checksum(raw.unseal(value['sealed_conflict']))
        except Exception:snapshot['evidence']=cr.checksum(value['sealed_conflict'])
    return cr.checksum(snapshot)


def public(value):
    if not value:return None
    value=dict(value)
    if value.get('status') in ('rechecking','applying') and value.get('lease_until',0)<=time.time():
        value.update(status='interrupted',can_apply=False,message='上次操作已超时或中断，请重新核验；不会自动重发更新。')
    output={k:value[k] for k in ('id','plan_id','source_hash','status','message','updated_at','checked_at',
        'analysis','review','review_pending','recommendation','reason','impact','can_apply','changes','grouped_changes','rule_options','adopted_rule_ids','error_code','checks','verified','verified_at','writes_committed','warning','relevant_changes','attempt_id','event_generation','auto_updated_fields','policy_scope','policy_scope_protocol','evidence_checks') if k in value}
    output['next_step']=next_step(value)
    output['execution_outcome']={'data':'verified' if (value.get('checks') or {}).get('data_verified') else 'written_pending_check' if value.get('writes_committed') else 'not_written',
        'rules':'loaded' if (value.get('checks') or {}).get('rule_loaded') else 'saved_pending_check' if (value.get('checks') or {}).get('rule_saved') else 'not_added'}
    return output


def recommendation(event):
    progress = event.get('resolution') or {}
    if event.get('source_kind') in (domains.AFF,domains.FIN):
        return dict(recommendation=progress.get('recommendation') or '先重新查询平台记录并核对差异。',
                    reason=progress.get('message'),impact=progress.get('impact') or '尚未修改数据。',can_apply=bool(progress.get('can_apply')))
    if not event.get('active') and progress.get('status')=='applied':
        return {'recommendation':'本次单次方案已执行，等待原同步任务复核整个区间。',
                'reason':'已保存变更历史并安排原断点重试，当前不能认定整店同步已完成。',
                'impact':('已启用你勾选的全部国家及店铺的公共字段规则，财务未修改。' if progress.get('adopted_rule_ids') else '没有新增自动更新规则，财务未修改。'), 'can_apply':False}
    if progress.get('source_hash') == event['source_hash'] and progress.get('recommendation'):
        if not progress.get('can_apply'):
            return {'recommendation':'先保留原数据，处理下面的问题后重新查询。',
                    'reason':progress.get('message') if progress.get('status')=='failed' else progress.get('reason'),
                    'impact':'目前不会更新订单，也不会启用新规则。','can_apply':False}
        labels=list(dict.fromkeys(c['label'] for c in progress.get('changes',[]) if c.get('policy')!='已批准自动更新')) or list(dict.fromkeys(c['label'] for c in progress.get('changes',[])))
        return {'recommendation':('将'+ '、'.join(labels[:3])+('等字段' if len(labels)>3 else '') +'更新为平台新值；其余按已批准规则处理。' if labels else '这笔订单已与平台一致，建议让后台继续同步。'),
                'reason':'平台查询成功，发现以下变化。请先核对旧值和新值。' if labels else progress.get('reason'),
                'impact':'仅更新本笔不会改变长期规则；只有选择更新并采纳勾选规则时才启用新规则。财务数据不变。',
                'can_apply':progress.get('can_apply',False)}
    if event.get('event_type') == 'failure':
        return {'recommendation':event.get('next_action'), 'reason':event.get('cause'),
                'impact':'不修改订单或财务数据，沿用现有同步调度。', 'can_apply':False}
    if event.get('source_kind') == 'affiliate_order_decision':
        return {'recommendation':'核对联盟订单原值与本次API返回，再确认是否允许更新。',
                'reason':'此表尚未批准自动覆盖规则，原值和本次完整原文均已保留。',
                'impact':'仅受影响的联盟订单待确认；其他联盟订单、订单及财务表继续同步。', 'can_apply':False}
    if event.get('source_kind') in ('summary_sync_alert','service_health_alert'):
        return {'recommendation':event.get('next_action'),'reason':event.get('cause'),
            'impact':event.get('impact'),'can_apply':False}
    if event.get('source_kind') == 'order_capture':
        return {'recommendation':'先重新查询这笔订单，再告诉你哪些内容需要修改。',
                'reason':'需要先取得平台最新数据，才能列出准确的修改内容。',
                'impact':'只读取这一笔订单并保存加密核验记录，不更新业务表、不推进同步游标。', 'can_apply':False}
    return {'recommendation':'保留数据，先查看原任务或财务事件的实际证据，再提供处理要求。',
            'reason':'此类事件尚未接入自动执行器，不能推断正确处理方式。',
            'impact':'不会自动更新财务记录或重新执行原任务。', 'can_apply':False}


def current(workspace, key, expected, conn):
    from app import completion_review as cr
    for kind in KINDS:
        # Key is workspace scoped, never accept a source identity from the browser.
        for payload, in conn.execute(select(store.records.c.payload).where(
                store.records.c.kind==kind, store.records.c.shop==workspace)):
            import json
            value=json.loads(payload)
            if cr.checksum([kind,value['id']])==key:
                if expected is not None and source_hash(value)!=expected:raise ValueError('原事件已变化，请刷新后重新生成方案')
                return kind,value
    raise LookupError('通知不存在')


def records(conn, workspace, shop_id, oid):
    result=[]
    for table in (orders.headers, orders.items):
        for row in conn.execute(select(table).where(*raw.key_clause(table,workspace,shop_id,order_id=oid))).mappings():
            result.append({'table':table.name,'line_item_id':row.get('line_item_id'),
                           'value':raw.unseal(row['sealed'])})
    if sum(r['table']==orders.headers.name for r in result)!=1:raise ValueError('订单公共记录不存在，不能生成更新方案')
    return sorted(result,key=lambda r:(r['table'],r['line_item_id'] or ''))


def build_plan(before, order, workspace=None, shop_id=None):
    from app.database_notifications import FIELD_LABELS
    lines=raw.validate_items(order)
    after=[{'table':orders.headers.name,'line_item_id':None,'value':{k:v for k,v in order.items() if k!='line_items'}}]
    after += [{'table':orders.items.name,'line_item_id':r['id'],'value':r} for r in lines]
    after=sorted(after,key=lambda r:(r['table'],r['line_item_id'] or ''))
    if [(r['table'],r['line_item_id']) for r in before]!=[(r['table'],r['line_item_id']) for r in after]:
        return after,[],False,'商品明细 ID 集合发生变化，需要专项核对；不能直接合并或覆盖。'
    changes=[]; supported=True
    from app.order_evidence import changed_fields
    for old,new in zip(before,after):
        for field in changed_fields(old['table'],old['value'],new['value']):
            a,b=old['value'].get(field),new['value'].get(field)
            if a==b:continue
            safe=field_catalog.reviewable(old['table'],field,a) and field_catalog.reviewable(old['table'],field,b)
            check=orders.evaluate_change(old['table'],old['value'],new['value'],[field],workspace,shop_id,order=order)
            if check['status'] in ('missing_evidence','identity_conflict'):supported=False
            allowed=check['allowed']
            supported &= safe or allowed
            changes.append({'field':field,'label':field_catalog.label(old['table'],field),'category':field_catalog.spec(old['table'],field)['category'],'reviewable':safe,
                'table':old['table'],'line_item_id':old['line_item_id'],
                'before':field_catalog.visible(old['table'],field,a),'after':field_catalog.visible(old['table'],field,b),'before_known':True,'after_known':True,'before_present':field in old['value'],'after_present':field in new['value'],'evidence_check':check,
                'is_time':field.endswith('_time'),'children':field_catalog.diff_tree(old['table'],field,a,b), 'policy':'已批准自动更新' if allowed else '尚未核验' if check['status']=='missing_evidence' else '本次需确认'})
    reason=('最新 API 已无数据差异，仅需解除该订单的旧阻塞，交由原同步任务重新核验。' if not changes else
            '本次 API 与数据库已完整对比；确认仅对这笔订单和下列确切值生效，不增加全局自动更新规则。')
    missing=[c['evidence_check']['message'] for c in changes if c['evidence_check']['status']=='missing_evidence']
    if missing:reason='；'.join(dict.fromkeys(missing))
    elif not supported:reason='还存在敏感或复杂字段，需要专项确认；本次尚未更新。'
    return after,changes,bool(supported),reason


async def fetch_order(workspace, shop_id, oid):
    import asyncio
    reply=await asyncio.wait_for(orders.call(workspace,shop_id,'/order/202507/orders',{'ids':oid}),timeout=45)
    rows=reply.get('data',{}).get('orders')
    if not isinstance(rows,list) or len(rows)!=1 or rows[0].get('id')!=oid:
        raise ValueError('API 返回的订单与请求不一致，未更新数据')
    return rows[0]



def request_sync(conn,workspace,shop_id):
    scheduled=False
    for cfg in store.list_records('capture_schedule',workspace):
        if cfg.get('shop_id')==shop_id and cfg.get('kind')=='orders' and cfg.get('enabled'):
            cfg.update(status='retry',next_at=time.time(),updated_at=time.time())
            store.put(conn,'capture_schedule',cfg,workspace);scheduled=True
    return scheduled


def effect_rows(plan):
    from app.order_evidence import changed_fields
    result=[]
    for old,new in zip(plan['before'],plan['after']):
        fields=changed_fields(old['table'],old['value'],new['value'])
        if fields:result.append({'table':old['table'],'line_item_id':old['line_item_id'],
            'before':{f:old['value'].get(f) for f in fields},'after':{f:new['value'].get(f) for f in fields}})
    return result


def relevant_conflicts(plan,local,order,auto_fields=None,workspace=None,shop_id=None):
    """Validate identities and confirmed fields, not the hash of unrelated API data."""
    incoming=[{'table':orders.headers.name,'line_item_id':None,'value':{k:v for k,v in order.items() if k!='line_items'}}]
    incoming += [{'table':orders.items.name,'line_item_id':r['id'],'value':r} for r in raw.validate_items(order)]
    def index(rows):return {(r['table'],r['line_item_id']):r['value'] for r in rows}
    old=index(plan['before']);db=index(local);live=index(incoming)
    if old.keys()!=db.keys() or old.keys()!=live.keys():return [{'label':'订单商品明细身份','reason':'明细集合变化'}]
    failures=[]
    from app.database_notifications import FIELD_LABELS
    for ident,record in old.items():
        identity_fields=('id','create_time') if ident[0]==orders.headers.name else ('id','sku_id')
        for field in identity_fields:
            if db[ident].get(field)!=record.get(field) or live[ident].get(field)!=record.get(field):
                failures.append({'field':field,'label':'订单或商品身份','reason':'身份变化'})
    for effect in effect_rows(plan):
        ident=(effect['table'],effect['line_item_id'])
        for field,target in effect['after'].items():
            if (effect['table'],effect['line_item_id'],field) in (auto_fields or set()) and orders.changes_allowed(effect['table'],db[ident],live[ident],[field],workspace,shop_id,order=order):
                continue
            if live[ident].get(field)!=target:
                failures.append({'field':field,'label':field_catalog.label(effect['table'],field),'reason':'平台新值又发生变化','confirmed':field_catalog.visible(effect['table'],field,target),'latest':field_catalog.visible(effect['table'],field,live[ident].get(field))})
            elif db[ident].get(field) not in (effect['before'][field],target):
                failures.append({'field':field,'label':field_catalog.label(effect['table'],field),'reason':'本地记录又发生变化','confirmed':field_catalog.visible(effect['table'],field,effect['before'][field]),'latest':field_catalog.visible(effect['table'],field,db[ident].get(field))})
    return failures



def automatic_effects(plan,local,order,auto_fields,workspace,shop_id):
    effects=effect_rows(plan)
    incoming={(orders.headers.name,None):{k:v for k,v in order.items() if k!='line_items'}}
    incoming.update({(orders.items.name,r['id']):r for r in raw.validate_items(order)})
    saved={(r['table'],r['line_item_id']):r['value'] for r in local}
    adjusted=[]
    for effect in effects:
        ident=(effect['table'],effect['line_item_id'])
        for field in list(effect['after']):
            if (effect['table'],effect['line_item_id'],field) not in auto_fields:continue
            if not orders.changes_allowed(effect['table'],saved[ident],incoming[ident],[field],workspace,shop_id,order=order):continue
            latest=incoming[ident].get(field)
            if latest!=effect['after'][field]:adjusted.append(field)
            effect['before'][field]=saved[ident].get(field)
            effect['after'][field]=latest
    return effects,sorted(set(adjusted))


def next_step(state):
    if state.get('verified'):return None
    if state.get('status') not in ('failed','partial','interrupted','needs_input'):return None
    if state.get('writes_committed'):
        return {'action':'verify','title':'先核验已提交的结果','reason':'更新已经提交。先检查数据和规则，不重复更新已成功部分。'}
    return {'action':'recheck','title':'重新查询并生成后续方案',
        'reason':'本次尚未写入订单，也未新增规则。重新获取最新差异后再确认；已有规则允许的字段自动处理。'}

def archive_state(workspace,state):
    from app.database_notice_history import archive
    context=state.get('event_context') or {}
    archive(workspace,{**context,'id':state['id'],'resolution':public(state),'active':False,
        'grouped_comparison':state.get('grouped_changes',[]),'rule_options':state.get('rule_options',[]),
        'source_hash':state.get('source_hash'),'request':state.get('decision_request')})
    with store.db(write=True) as conn:
        latest=store.get(state['id'],'database_resolution',workspace,conn)
        if latest and latest.get('verified') and latest.get('plan_id')==state.get('plan_id') and not latest.get('archive_written'):
            latest['archive_written']=True
            store.put(conn,'database_resolution',latest,workspace)


def verify(workspace,key):
    """Read back committed effects and a real sync consumer's policy acknowledgement."""
    from app.database_notice_history import write_state
    from app.order_policy_runtime import rule_status
    with store.db(write=True) as conn:
        state=store.get(key,'database_resolution',workspace,conn)
        if not state:raise LookupError('处理记录不存在')
        if state.get('verified'):return public(state)
        if not state.get('writes_committed'):raise ValueError('尚未执行更新，请先查看方案')
        if state.get('lease_until',0)>time.time():raise ValueError('执行仍在进行')
        checks=dict(state.get('checks') or {})
        try:
            evidence=raw.unseal(state['sealed_effect'])
            checks['data_verified']=False
            if isinstance(evidence,dict):
                if not domains.matches(conn,workspace,state,evidence):raise ValueError('回读与已确认方案不符，请核对数据。')
                checks.update(data_verified=True,data_checked_at=time.time(),history_verified=True)
            elif checks.get('ignored'):
                from app.order_ignored_changes import key as ignore_key
                ignored=store.get(ignore_key(state['shop_id'],state['order_id']),'order_ignored_change',workspace,conn)
                if not ignored or ignored['decision_id']!=state['plan_id']:raise ValueError('忽略记录不匹配')
                stored=raw.unseal(ignored['sealed'])
                if not all(any(v['table']==r['table'] and v['line_item_id']==r['line_item_id'] and
                    all(v['after'].get(k)==x for k,x in r['after'].items()) for v in stored) for r in evidence):
                    raise ValueError('忽略范围不匹配')
                checks.update(data_verified=True,data_checked_at=time.time())
            else:
                saved={(r['table'],r['line_item_id']):r['value'] for r in records(conn,workspace,state['shop_id'],state['order_id'])}
                okay=all(all(saved[(r['table'],r['line_item_id'])].get(f)==v for f,v in r['after'].items()) for r in evidence)
                checks.update(data_verified=okay,data_checked_at=time.time())
                if not okay:raise ValueError('数据回读与确认值不符，请重新查询差异；不会再次覆盖已执行的数据。')
            target=state.get('rule_target_version')
            if target:
                loaded=rule_status(conn,workspace,state['shop_id'],target)
                checks.update(rule_saved=True,rule_loaded=loaded=='loaded',rule_version=target)
                if loaded=='failed':raise ValueError('同步程序报告规则加载失败，请检查规则后重试核验。')
                if loaded=='conflict':raise ValueError('规则版本已被修改或停用，请核对规则；不会自动覆盖新版本。')
                if loaded!='loaded':
                    state.update(status='partial' if time.time()-state.get('committed_at',time.time())>300 else 'verifying',
                        verified=False,checks=checks,message='数据已核验，等待同步程序确认停用本次规则。' if checks.get('rule_cancelled') else '数据已回读核验；规则已保存，等待同步程序确认加载。',
                        warning='超过5分钟未确认加载，请检查同步服务后重试核验。' if time.time()-state.get('committed_at',time.time())>300 else None)
                    if state.get('status')=='partial':state['message']='数据已核验；规则停用尚未确认，请检查同步服务。' if checks.get('rule_cancelled') else '数据已更新；规则尚未确认加载，请检查同步服务并重新核验。'
                    previous=store.get(key,'database_resolution',workspace,conn)
                    if any(previous.get(k)!=state.get(k) for k in ('status','checks','message','warning')):
                        state['updated_at']=time.time();write_state(conn,workspace,state)
                    return public(state)
            else:
                checks.update(rule_saved=None,rule_loaded=None)
                checks.pop('rule_version',None)
            if not assistant.gate(conn,workspace,state,evidence,checks):return public(state)
            cancelled=checks.get('rule_cancelled')
            state.update(status='applied',verified=True,verified_at=time.time(),checks=checks,can_apply=False,
                message=(('数据已核验；本次新增规则已取消，并确认停用。' if target else '数据已核验；已放弃本次规则请求，其他版本保持原样。') if cancelled else '数据已回读核验，新增规则已由同步程序确认加载。' if target else '本次数据已回读核验，未新增规则。'),warning=None)
            if checks.get('sync_scheduled') is False:state['message']+=' 后续订单调度未启用。'
            try:kind,source=current(workspace,key,None,conn)
            except LookupError:kind,source=None,{}
            if checks.get('ignored'):
                state.update(status='ignored',message='已核验本次忽略范围，保留原值。')
            if isinstance(evidence,dict) and kind not in (domains.AFF,domains.FIN):raise ValueError('未找到对应的原始通知。')
            if kind in (domains.AFF,domains.FIN):
                if source_hash(source)!=state['source_hash']:raise ValueError('原事件已变化，请核查来源。')
                if kind==domains.FIN:
                    from app.order_financial_summary import mark_dirty,remember_query
                    if evidence['domain']=='sku':
                        remember_query(conn,workspace,state['shop_id'],state['order_id'],'completed',state['committed_at'],
                                       origin='order_api',request_id=state.get('request_id'))
                    mark_dirty(conn,workspace,state['shop_id'],state['order_id'])
                source.update(status='resolved',resolved_at=time.time(),resolution_plan_id=state['plan_id'])
                store.put(conn,kind,source,workspace)
            if kind=='order_capture' and source_hash(source)==state['source_hash']:
                source.update(status='retry',changed_fields=None,sealed_conflict=None,sealed_context=None,error=None,resolution_plan_id=state['plan_id'])
                store.put(conn,kind,source,workspace)
                request_sync(conn,workspace,state['shop_id'])
            for alert in store.list_records('capture_sync_alert',workspace) if kind=='order_capture' else ():
                if (alert.get('shop_id')==state['shop_id'] and alert.get('code')=='ORDER_REVIEW_REQUIRED' and
                    ((alert.get('detail') or {}).get('business_key') or {}).get('order_id')==state['order_id'] and alert.get('status')=='active'):
                    alert.update(status='resolved',resolved_at=time.time(),resolution_plan_id=state['plan_id']);store.put(conn,'capture_sync_alert',alert,workspace)
            write_state(conn,workspace,state)
        except Exception as exc:
            state.update(status='partial',verified=False,checks=checks,can_apply=False,verification_blocked=True,
                message=str(exc) if isinstance(exc,ValueError) else '执行已提交，但核验未完成；请重试核验，不要重复更新。',
                warning='存在未完成的核验事项',updated_at=time.time())
            write_state(conn,workspace,state)
    if state.get('verified'):archive_state(workspace,state)
    return public(state)



def cancel_rule_request(workspace,key,expected):
    from app.database_notice_history import write_state
    from app.order_policy_runtime import policy_id,save_policy
    with store.db(write=True) as conn:
        state=store.get(key,'database_resolution',workspace,conn)
        if not state:raise LookupError('处理记录不存在')
        if state.get('source_hash')!=expected or state.get('verified'):raise ValueError('处理状态已变化，请刷新')
        if state.get('review_pending') or (state.get('checks') or {}).get('rule_loaded') or not state.get('writes_committed') or not (state.get('checks') or {}).get('data_verified') or not state.get('rule_target_version'):
            raise ValueError('只有数据已核验、规则仍未完成时才能放弃本次规则请求')
        policy=store.get(policy_id(state['shop_id'],workspace=workspace),'order_update_policy',workspace,conn) or {}
        if policy.get('version')==state['rule_target_version'] and policy.get('request_id')==(state.get('rule_origin_plan_id') or state.get('plan_id')):
            before_policy=state.get('rule_before') or {'fields':list(set(policy.get('fields',[]))-{'collection_due_time'}),'rules':[r for r in policy.get('rules',[]) if r['id'] not in state.get('adopted_rule_ids',[])]}
            disabled=save_policy(conn,workspace,state['shop_id'],before_policy['fields'],'cancel:'+state['plan_id'],rules=before_policy['rules'])
            target=disabled['version']
        else:target=None  # A newer user's version must never be overwritten.
        state.update(rule_target_version=target,adopted_rule_ids=[],attempt_id=str(uuid4()),action='cancel_rule',
            status='verifying',verified=False,verification_blocked=False,updated_at=time.time(),committed_at=time.time(),
            message='已放弃本次新增规则，核验数据保留；等待确认规则状态。')
        assistant.freeze(state,raw.unseal(state['sealed_effect']),[])
        state.setdefault('checks',{}).update(rule_cancelled=True,rule_loaded=False)
        request_sync(conn,workspace,state['shop_id']);write_state(conn,workspace,state)
    return verify(workspace,key)

async def act(workspace,key,expected,action,plan_id=None,adopt_rule_ids=None,*,automatic=False):
    if automatic and action!='recheck':raise ValueError('后台仅允许生成方案')
    with field_catalog.names_scope(workspace):
        result=await _act(workspace,key,expected,action,plan_id,adopt_rule_ids,automatic)
    if action=='recheck' and result.get('status') in ('ready','failed','needs_input'):
        await asyncio.to_thread(assistant.advise,workspace,key)
        return public(store.get(key,'database_resolution',workspace))
    return result


async def _act(workspace,key,expected,action,plan_id=None,adopt_rule_ids=None,automatic=False):
    from app.database_notice_history import write_state
    from app.order_policy_runtime import policy_id
    if action=='cancel_rule':return cancel_rule_request(workspace,key,expected)
    adopt_rule_ids=sorted(set(adopt_rule_ids or []))
    if action not in ('apply','verify') and adopt_rule_ids:raise ValueError('仅确认更新时才能采纳规则')
    now=time.time();token=str(uuid4())
    with store.db(write=True) as conn:
        previous=store.get(key,'database_resolution',workspace,conn) or {}
        if automatic:
            req=store.get(key,'database_decision_request',workspace,conn) or {}
            if previous.get('source_hash')==expected or req.get('source_hash')==expected:raise ValueError('已处理')
        if previous.get('writes_committed') and not previous.get('verified') and action!='verify':
            raise ValueError('请先核验已提交结果，不能重新执行')
        if previous.get('verified'):
            if action=='apply' and previous.get('plan_id')==plan_id and previous.get('source_hash')==expected:
                if sorted(previous.get('adopted_rule_ids',[]))!=adopt_rule_ids:raise ValueError('该方案已经执行，不能改变当时的规则选择')
                return public(previous)
            if action=='verify' and previous.get('source_hash')==expected:return public(previous)
        if previous.get('lease_until',0)>now:raise ValueError('该事件正在处理，请稍后刷新进度')
        if action=='verify':
            if previous.get('status')=='applied' and not previous.get('verified') and previous.get('sealed_plan'):
                _,legacy_source=current(workspace,key,None,conn)
                legacy_plan=raw.unseal(previous['sealed_plan'])
                header=next(r['value'] for r in legacy_plan['before'] if r['table']==orders.headers.name)
                from app.order_policy_runtime import version
                policy=store.get(policy_id(legacy_source['shop_id'],workspace=workspace),'order_update_policy',workspace,conn) or {}
                adopted=previous.get('adopted_rule_ids') or []
                target=(policy.get('version') or version(policy)) if adopted and 'collection_due_time' in policy.get('fields',[]) else 'missing-policy' if adopted else None
                previous.update(writes_committed=True,sealed_effect=raw.seal(effect_rows(legacy_plan)),shop_id=legacy_source['shop_id'],order_id=header['id'],
                    rule_target_version=target,checks={},event_context={'source_kind':'order_capture','source_id':legacy_source['id'],'shop_id':legacy_source['shop_id'],
                    'business_key':{'order_id':header['id']},'title':'历史订单更新核验','category':'sync','created_at':now})
            if expected!=previous.get('source_hash'):raise ValueError('核验记录版本不符，请刷新')
        else:
            kind,value=current(workspace,key,expected,conn)
            if kind in (domains.AFF,domains.FIN):
                if action not in ('recheck','apply') or adopt_rule_ids or value.get('status')!='pending':
                    raise ValueError('该事项不支持此操作')
            elif kind!='order_capture' or value.get('status')!='conflict':raise ValueError('此通知已不是待处理的订单冲突，请刷新通知列表；同步失败请查看同步异常。')
            if previous.get('writes_committed') and not previous.get('verified') and action=='apply':
                raise ValueError('前次已提交数据，请先核验结果，不要重复执行')
            if action in ('apply','ignore') and previous.get('policy_scope_protocol')!='common-evidence-v1':
                raise ValueError('规则范围已统一为全部店铺，请重新查询并确认公共规则范围。')
            if action in ('apply','ignore') and (previous.get('plan_id')!=plan_id or previous.get('source_hash')!=expected or
                    previous.get('status')!='ready' or not previous.get('can_apply') or now-previous.get('checked_at',0)>600):
                raise ValueError('方案已过期或不可执行，请重新查询')
        if action=='verify':
            state={**previous,'attempt_id':str(uuid4()),'action':'verify','updated_at':now}
            write_state(conn,workspace,state)
        else:
            from app.completion_review import checksum
            observation=store.get(key,'database_notice_observation',workspace,conn) or {}
            problem_key=checksum([kind,value.get('business_key'),value.get('table')])
            generation=previous.get('event_generation') if not previous.get('verified') and previous.get('problem_key')==problem_key else observation.get('generation') or str(uuid4())
            decision=store.get(key,'database_decision_request',workspace,conn)
            if decision and (decision.get('source_hash')!=expected or (observation.get('previous_event_id') and decision.get('created_at',0)<observation.get('first_seen_at',0))):decision=None
            if action=='recheck' and (previous.get('verified') or previous.get('source_hash')!=expected):previous={}
            state={**previous,'id':key,'event_generation':generation,'problem_key':problem_key,'decision_request':decision,'source_hash':expected,'token':token,'lease_until':now+120,
                'archive_written':False,'verified':False,'status':'rechecking' if action=='recheck' else 'applying','attempt_id':str(uuid4()),'action':action,'updated_at':now,
                'message':'正在查询最新订单。' if action=='recheck' else '正在执行并核验。',
                'event_context':{'observation':observation,'source_kind':kind,'source_id':value['id'],'shop_id':value.get('shop_id'),
                    'business_key':value.get('business_key'),'title':'订单同步需要确认','category':'sync','event_type':'conflict','created_at':now}}
            state['event_context']['title']=domains.TITLES[kind]+'同步需要确认'
            if action=='recheck':
                state.update(analysis=None,warning=None,error_code=None,relevant_changes=[],reason=None,impact=None,can_apply=False,changes=[],rule_options=[],review=None,checks={},recommendation=None)
            write_state(conn,workspace,state)
    if action=='verify':return verify(workspace,key)
    try:
        if not (value.get('business_key') or {}).get('order_id'):
            raise ValueError('原事件未提供订单号，无法定位单笔记录。请先核查对应同步任务，保留现有数据。')
        oid=raw.identifier(value['business_key']['order_id'],'订单 ID')
        shop_id=raw.identifier(value.get('shop_id'),'店铺 ID')
        state.update(order_id=oid,shop_id=shop_id)
        if kind=='order_capture':order=await fetch_order(workspace,shop_id,oid)
        else:response=await domains.fetch(workspace,shop_id,oid,kind,value)
        with store.db(write=True) as conn:
            current(workspace,key,expected,conn)
            locked=store.get(key,'database_resolution',workspace,conn)
            if locked.get('token')!=token or locked.get('lease_until',0)<=time.time():raise ValueError('操作已过期，请重新查询')
            if kind=='order_capture':before=records(conn,workspace,shop_id,oid)
            if kind!= 'order_capture':
                domains.process(conn,workspace,state,value,response,action)
            elif action=='recheck':
                from app.database_change_plan import group_changes,rules
                field_catalog.register(conn,workspace,orders.headers.name,{k:v for k,v in order.items() if k!='line_items'})
                for line in order.get('line_items',[]):field_catalog.register(conn,workspace,orders.items.name,line)
                after,changes,can_apply,reason=build_plan(before,order,workspace,shop_id)
                grouped=group_changes(changes)
                if any(c['inconsistent'] for c in grouped):can_apply=False;reason='同一字段来源新值不一致，需要核对。'
                from app.order_evidence import contexts_from_records,evidence
                contexts=contexts_from_records(before,after)
                options=rules(grouped,shop_id,workspace,contexts=contexts)
                custom=state.get('decision_request') or {}
                proposal=custom.get('proposal') or {}
                if custom.get('source_hash')==expected and proposal.get('type')=='allow_field':
                    requested=proposal.get('field')
                    if requested and not any(requested in o.get('fields',[]) for o in options):
                        options += rules([{'field':requested,'label':field_catalog.label(orders.headers.name,requested),'table':orders.headers.name,
                            'before_known':requested in next(r['value'] for r in before if r['table']==orders.headers.name),'after_known':requested in order,'before':order.get(requested),'after':order.get(requested),
                            'policy':'已批准自动更新' if orders.changes_allowed(orders.headers.name,{},order,[requested],workspace,shop_id,conn=conn) else '本次需确认'}],shop_id,workspace,contexts=contexts)
                state.update(status='ready' if can_apply else 'needs_input',plan_id=str(uuid4()),shop_id=shop_id,order_id=oid,
                    writes_committed=False,verified=False,checks={},auto_updated_fields=[],pending_rule_target=previous.get('rule_target_version') if not (previous.get('checks') or {}).get('rule_loaded') else None,
                    checked_at=time.time(),policy_scope='workspace',policy_scope_protocol='common-evidence-v1',evidence_checks=[c.get('evidence_check') for c in changes],can_apply=can_apply,changes=changes,grouped_changes=grouped,rule_options=options,
                    recommendation='核对变化后确认处理。',reason=reason,impact='按勾选范围执行。',relevant_changes=[],
                    sealed_plan=raw.seal({'before':before,'after':after,'evidence':evidence(before,after,workspace,shop_id,oid,time.time()),'rule_options':options,'policy_version':(store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}).get('version')}),
                    message='最新差异已列出，请确认处理。' if can_apply else reason)
            else:
                plan=raw.unseal(previous['sealed_plan'])
                auto_fields={(c.get('table'),c.get('line_item_id'),c['field']) for c in previous.get('changes',[]) if c.get('policy')=='已批准自动更新'} if action=='apply' else set()
                conflicts=relevant_conflicts(plan,before,order,auto_fields,workspace,shop_id)
                if conflicts:
                    state['relevant_changes']=conflicts
                    raise ValueError('已确认字段又发生变化：'+'、'.join(dict.fromkeys(c['label'] for c in conflicts))+'。请重新查询后确认。')
                selectable={r['id']:r for r in plan.get('rule_options',[]) if r.get('selectable') and r.get('kind')=='proposal'}
                if not set(adopt_rule_ids)<=selectable.keys():raise ValueError('勾选规则不在当前方案中')
                for cfg in store.list_records('capture_schedule',workspace):
                    if cfg.get('shop_id')==shop_id and cfg.get('kind')=='orders' and cfg.get('lease_until',0)>time.time():raise ValueError('订单同步正在运行，请稍后重试')
                effects,adjusted=automatic_effects(plan,before,order,auto_fields,workspace,shop_id) if action=='apply' else (effect_rows(plan),[])
                assistant.freeze(state,effects,adopt_rule_ids)
                if action=='ignore':
                    from app.order_ignored_changes import save_ignored
                    save_ignored(conn,workspace,shop_id,oid,effects,previous['plan_id'])
                    state.update(status='verifying',verified=False,writes_committed=True,committed_at=time.time(),
                        sealed_effect=raw.seal(effects),can_apply=False,checks={'ignored':True},message='正在核验忽略范围。')
                else:
                    from app.database_change_plan import group_changes
                    actual={(r['table'],r['line_item_id']):r for r in effects}
                    changed=[]
                    for c in previous.get('changes',[]):
                        effect=actual.get((c.get('table'),c.get('line_item_id')))
                        changed.append({**c,'before':effect['before'][c['field']],'after':effect['after'][c['field']]} if effect and c['field'] in effect['after'] else c)
                    state.update(changes=changed,grouped_changes=group_changes(changed),auto_updated_fields=adjusted)
                    local={(r['table'],r['line_item_id']):r['value'] for r in before}
                    for effect in effects:
                        table=orders.headers if effect['table']==orders.headers.name else orders.items
                        identity={'order_id':oid}
                        if table is orders.items:identity['line_item_id']=effect['line_item_id']
                        existing=local[(effect['table'],effect['line_item_id'])]
                        fields=[f for f,v in effect['after'].items() if existing.get(f)!=v]
                        if not fields:continue
                        updated={**existing,**effect['after']}
                        store.put(conn,'order_field_change',{'id':str(uuid4()),'table':table.name,
                            'business_key':{'shop_id':shop_id,**identity},'fields':fields,'policy':'notification:'+previous['plan_id'],
                            'observed_at':time.time(),'sealed_change':raw.seal({'before':{f:existing.get(f) for f in fields},'after':{f:updated.get(f) for f in fields}})},workspace)
                        updates={'sealed':raw.seal(updated),'content_hash':raw.digest(updated),'observed_at':time.time()}
                        if table is orders.headers:updates['status']=updated.get('status')
                        conn.execute(update(table).where(*raw.key_clause(table,workspace,shop_id,**identity)).values(**updates))
                    target=previous.get('pending_rule_target')
                    if adopt_rule_ids:
                        from app.order_policy_runtime import save_policy,policy_id
                        from app.field_rules import validate,legacy_rule
                        selected_definitions=[]
                        for rule_id in adopt_rule_ids:
                            definition=selectable[rule_id].get('definition')
                            if not definition and rule_id!='headers:collection_due_time':raise ValueError('规则定义缺失，请重新查询生成方案')
                            selected_definitions.append(validate(definition or legacy_rule()))
                        state['rule_before']={'fields':list((store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}).get('fields',[])),'rules':list((store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}).get('rules',[]))}
                        policy=store.get(policy_id(shop_id,workspace=workspace),'order_update_policy',workspace,conn) or {}
                        if policy.get('version')!=plan.get('policy_version'):raise ValueError('规则版本已变化，请重新查询后决定，不能覆盖现有规则。')
                        definitions={r['id']:r for r in policy.get('rules',[])}
                        for definition in selected_definitions:
                            if definition['id'] in definitions and definitions[definition['id']]!=definition:raise ValueError('同一公共规则标识已有不同定义，请先确认冲突')
                            definitions[definition['id']]=definition
                        legacy_fields=set(policy.get('fields',[]))|({'collection_due_time'} if any(r['id']=='headers:collection_due_time' for r in selected_definitions) else set())
                        new=save_policy(conn,workspace,shop_id,legacy_fields,previous['plan_id'],rules=list(definitions.values()))
                        target=new['version']
                    from app.order_financial_summary import mark_dirty
                    mark_dirty(conn,workspace,shop_id,oid)
                    scheduled=request_sync(conn,workspace,shop_id)
                    state.update(status='verifying',verified=False,verification_blocked=False,writes_committed=True,committed_at=time.time(),
                        checks={'sync_scheduled':scheduled},rule_target_version=target,sealed_effect=raw.seal(effects),shop_id=shop_id,order_id=oid,
                        rule_origin_plan_id=previous['plan_id'] if adopt_rule_ids else previous.get('rule_origin_plan_id'),adopted_rule_ids=adopt_rule_ids,can_apply=False,message='更新已提交，正在回读核验。',
                        warning=None if scheduled else '同步调度未启用，新增规则无法确认加载。')
            state.update(token=None,lease_until=0,updated_at=time.time())
            write_state(conn,workspace,state)
        if state.get('verified'):archive_state(workspace,state)
        if action in ('apply','ignore'):return verify(workspace,key)
        return public(state)
    except Exception as exc:
        from app.failure_policy import exception_data
        with store.db(write=True) as conn:
            locked=store.get(key,'database_resolution',workspace,conn) or {}
            if locked.get('token')==token:
                if state.get("relevant_changes"):locked["relevant_changes"]=state["relevant_changes"]
                state=locked
                if kind!= 'order_capture' and action=='recheck':
                    from app.database_notifications import financial_comparison
                    state['changes']=financial_comparison(value)
                state.update(status='partial' if locked.get('writes_committed') else 'failed',can_apply=False,
                    error_code=exception_data(exc).get('code'),
                    message=(str(exc) if isinstance(exc,ValueError) and not isinstance(exc,raw.LedgerError)
                             else '财务明细不满足已批准的计算规则，请核对结算单和调整记录。' if kind==domains.FIN and isinstance(exc,raw.LedgerError)
                             else '本次未完成，请查看错误原因后重试。'),
                    token=None,lease_until=0,updated_at=time.time())
                write_state(conn,workspace,state)
        return public(state)
