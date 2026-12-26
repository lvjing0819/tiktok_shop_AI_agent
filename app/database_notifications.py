"""One inbox over original sync/decision/review sources, without resolving them."""
import time
from app import store, completion_review as cr

SOURCES={'summary_sync_alert','service_health_alert','order_capture','affiliate_order_decision','financial_decision','capture_sync_alert','agent_notification'}


from app import field_catalog
FIELD_LABELS = field_catalog.NAMES
ERROR_LABELS = {
    'SUMMARY_REFRESH_FAILED':'本地汇总刷新未完成，任务已保留，将在服务恢复后继续。',
    'DATABASE_BUSY':'本地数据库正在被其他事务占用，本轮写入未完成；不是TikTok接口拒绝。',
    'DATABASE_ERROR':'本地数据库操作失败，需要查看具体数据库错误。',
    'DATABASE_READ_ONLY':'本地数据库不可写，请检查数据库文件权限。',
    'DATABASE_FULL':'本地数据库空间不足，写入未完成。',
    'DATABASE_CORRUPT':'本地数据库完整性异常，需先核验备份和数据库。',
    'DATABASE_CONSTRAINT':'本地数据库唯一键或约束校验失败，不能跳过或覆盖。',
    'NETWORK_TIMEOUT': '连接平台超时，本轮未完成同步。',
    'RATE_LIMITED': '平台限制请求频率，本轮同步未完成。',
    'UPSTREAM_UNAVAILABLE': '平台服务暂时不可用。',
    'UPSTREAM_BUSINESS': '平台返回业务错误，请核对下方平台错误码；不能按 HTTP 状态猜测具体业务原因。',
    'AUTH_REQUIRED': '店铺授权无效或缺失，需要重新授权。',
    'AUTH_EXPIRED': '店铺授权已过期，需要检查令牌刷新或重新授权。',
    'PERMISSION_DENIED': '当前店铺授权缺少接口权限，需要核对应用权限和授权范围。',
    'NETWORK_UNAVAILABLE': '同步执行环境无法连接平台，未取得有效 API 结果。不能据此认定 TikTok 拒绝了请求。',
    'CAPTURE_START_FAILED': '同步子进程启动失败。',
    'OTHER_MODE_UNFINISHED': '上一轮同步尚未完成，当前模式无法启动。',
    'ORDER_REVIEW_REQUIRED': '订单数据变化超出已批准的自动更新规则。',
    'FINANCE_REVIEW_REQUIRED': '财务数据出现尚待确认的情况。',
    'AFFILIATE_REVIEW_REQUIRED':'联盟订单数据变化需要确认，原值未覆盖。',
    'CAPTURE_FAILED': '同步未完成；原记录没有保存更具体的失败原因。',
}


def sync_context(workspace, value, kind):
    schedules = [r for r in store.list_records('capture_schedule', workspace)
                 if r.get('shop_id') == value.get('shop_id') and r.get('kind') == kind]
    schedule = max(schedules, key=lambda r:r.get('updated_at', 0), default={})
    captures = [r for r in store.list_records({'orders':'order_capture','finance':'finance_capture','affiliate':'affiliate_order_capture'}.get(kind,'finance_capture'), workspace)
                if r.get('shop_id') == value.get('shop_id')]
    capture = max(captures, key=lambda r:r.get('started_at', 0), default={})
    return schedule, capture


def comparison(workspace, value):
    from app import order_capture as orders, order_ledger as raw
    from sqlalchemy import select
    fields = value.get('changed_fields') or []
    before, after = {}, {}
    if value.get('sealed_conflict'):
        try:
            evidence = raw.unseal(value['sealed_conflict'])
            before, after = evidence.get('before', {}), evidence.get('after', {})
        except Exception:
            pass  # Missing evidence must never be invented or leak ciphertext.
    elif value.get('table') in (orders.headers.name, orders.items.name):
        table = orders.headers if value['table'] == orders.headers.name else orders.items
        key = value.get('business_key') or {}
        identity = {k:key[k] for k in ('order_id', 'line_item_id') if k in key}
        required = {'order_id'} | ({'line_item_id'} if table is orders.items else set())
        if required <= identity.keys() and value.get('shop_id'):
            with store.db() as conn:
                sealed = conn.execute(select(table.c.sealed).where(*raw.key_clause(
                    table, workspace, value['shop_id'], **identity))).scalar_one_or_none()
            if sealed:
                try: before = raw.unseal(sealed)
                except Exception: pass
    from app.order_evidence import record_contexts
    contexts=record_contexts(value,workspace) or {}
    rows = []
    for field in fields:
        # Names are independent of visibility; sensitive values are masked recursively.
        table_name=value.get('table') or field_catalog.ORDER
        meta=field_catalog.spec(table_name,field)
        safe=field_catalog.reviewable(table_name,field,before.get(field)) and field_catalog.reviewable(table_name,field,after.get(field))
        entry=contexts.get((table_name,(value.get('business_key') or {}).get('line_item_id'))) or {}
        check=orders.evaluate_change(table_name,entry.get('before'),entry.get('after'),[field],workspace,value.get('shop_id'),complete=bool(entry.get('complete')))
        approved=check['allowed']
        rows.append({'field':field, 'label':meta['name'],'table':table_name,'line_item_id':(value.get('business_key') or {}).get('line_item_id'),'category':meta['category'],'reviewable':safe,
                     'before_known':field in before, 'after_known':field in after,
                     'before':field_catalog.visible(table_name,field,before.get(field)), 'after':field_catalog.visible(table_name,field,after.get(field)),
                     'policy':'已批准自动更新' if approved else '尚未核验' if check['status']=='missing_evidence' else '需要确认','evidence_check':check,
                     'is_time':field.endswith('_time'),'children':field_catalog.diff_tree(table_name,field,before.get(field),after.get(field))})
    return rows



def financial_comparison(value):
    from app.order_ledger import unseal
    table=value.get('table') or 'platform_financial_records_v1'
    try:evidence=unseal(value['sealed_evidence'])
    except Exception:return []
    before=evidence.get('before') if isinstance(evidence,dict) else None
    after=evidence.get('after') if isinstance(evidence,dict) else evidence
    if not isinstance(before,dict):before={}
    if not isinstance(after,dict):after=evidence if isinstance(evidence,dict) else {'record':evidence}
    rows=[]
    for field in sorted(set(before)|set(after)):
        if before.get(field)==after.get(field):continue
        rows.append({'field':field,'label':field_catalog.label(table,field),'table':table,'category':'immutable_finance',
            'reviewable':False,'before_known':field in before,'after_known':field in after,
            'before':field_catalog.visible(table,field,before.get(field)),'after':field_catalog.visible(table,field,after.get(field)),
            'policy':'本次需确认','is_time':field.endswith('_time'),
            'children':field_catalog.diff_tree(table,field,before.get(field),after.get(field))})
    return rows

def explain(workspace, kind, value, active):
    if kind in ('summary_sync_alert','service_health_alert'):
        labels={'api':'本机API','worker':'Agent后台','capture':'数据同步调度','affiliate':'达人任务后台','summary':'汇总刷新服务'}
        if kind=='summary_sync_alert':
            reqs=[r for r in store.list_records('summary_repair_request',workspace) if r['shop_id']==value.get('shop_id')]
            req=max(reqs,key=lambda r:r['requested_at'],default=None)
            status=next((s for s in store.list_records('summary_service_status',workspace) if s['shop_id']==value.get('shop_id')),{})
            cause={'SUMMARY_REVIEW_REQUIRED':'源数据存在待确认情况，汇总未覆盖。','SUMMARY_BACKLOG':'汇总刷新有积压，部分新数据还未反映到看板。'}.get(value.get('code'),ERROR_LABELS.get(value.get('code'),'汇总刷新暂未完成。'))
            return {'event_type':'failure','requires_decision':False,'error_code':value.get('code'),'cause':cause,
                'next_action':'系统保留队列并自动恢复；可点击立即检查并补算。财务规则不明确时请处理对应财务通知。',
                'impact':'只影响派生汇总的新鲜度，不修改原始订单、财务或更新规则。',
                'summary_status':status,'local_repair':req,'local_repair_available':active,
                'execution_message':req.get('message') if not active and req and req.get('status')=='succeeded' else
                    '本轮汇总刷新已回读核验，当前无待刷新记录；原始数据未修改。' if not active else None}
        return {'event_type':'failure','requires_decision':False,'error_code':value.get('code'),
            'cause':labels.get(value.get('role'),value.get('role','后台服务'))+'：'+value.get('message','版本或心跳未通过检查'),
            'next_action':'使用项目安全重载脚本加载对应服务，再核对版本和心跳；不要强制停止正在执行的业务任务。',
            'impact':'缺少当前版本运行证明，相关功能不会被当作已完成部署。',
            'execution_message':'已收到当前版本服务的有效心跳。' if not active else None}
    if kind in ('financial_decision','affiliate_order_decision'):
        return {'requires_decision':active,'event_type':'decision','comparison':financial_comparison(value)}
    if kind not in ('order_capture', 'capture_sync_alert'):
        return {'requires_decision':active, 'event_type':'review' if kind=='agent_notification' else 'decision'}
    family = 'orders' if kind == 'order_capture' else value.get('kind')
    schedule, capture = sync_context(workspace, value, family)
    conflict = kind == 'order_capture'
    code = value.get('code')
    info = {}
    if not conflict and active:
        from app.capture_progress import failure
        info = failure(workspace,schedule,capture)
        code = info.get('code') or code
    if conflict:
        cause = 'API 返回的订单数据与已保存数据不同，其中存在未获准自动更新的字段，整页更新已暂停。'
        action = '先核对下方原值、新值及规则。新值缺失时，需重新读取 API 补齐证据，暂不提交更新决定。'
    else:
        cause = ERROR_LABELS.get(code, '同步发生错误，错误代码：' + cr.clean(str(code or '未记录')) + '。')
        action = ('无需决定是否覆盖数据；系统会按下列调度状态再次尝试。若持续失败，应检查后端网络或授权。'
                  if schedule.get('enabled') else '当前没有启用的自动调度，需要检查后台同步服务配置。')
    if code in ('AUTH_REQUIRED', 'AUTH_EXPIRED', 'PERMISSION_DENIED'):
        action = '需要检查店铺授权或权限，可前往店铺授权页面处理；无需决定是否覆盖数据库原值。'
    label = {'orders':'订单','finance':'财务','affiliate':'联盟订单'}.get(family,'同步')
    retry = {'retry':'等待自动重试', 'failed':'本轮重试结束，等待下一同步周期',
             'blocked':'等待处理阻塞事项', 'running':'正在同步', 'completed':'最近一轮已完成',
             'waiting':'等待执行', 'attention':'同步完成，仍有待确认事项'}.get(schedule.get('status'), '调度状态未记录')
    from app.capture_scheduler_routes import request_version
    queued=active and not conflict and schedule.get('enabled') and isinstance(schedule.get('next_at'),(int,float)) and schedule['next_at']<=time.time() and any(
        other.get('kind')==family and other.get('shop_id')!=value.get('shop_id') and other.get('status')=='running' and other.get('lease_until',0)>time.time()
        for other in store.list_records('capture_schedule',workspace))
    if active and not conflict:
        if schedule.get('status')=='running':
            retry='本店正在恢复同步；原告警将在完整成功后解除'
        elif queued:retry='已排队，等待其他同类同步任务完成'
    retry_request=({'schedule_id':schedule['id'],'version':request_version(schedule)} if active and not conflict and schedule.get('id') and schedule.get('enabled') and schedule.get('status')!='blocked' and code not in ('AUTH_REQUIRED','AUTH_EXPIRED','PERMISSION_DENIED') else None)
    from app import capture_progress
    sync_status = capture_progress.snapshot(workspace,schedule) if active and not conflict and schedule.get('kind') in ('orders','finance','affiliate') else None
    retry_result = None
    if not active and not conflict and schedule.get('retry_request_id'):
        receipt=store.get(schedule['retry_request_id'],'capture_retry_request',workspace)
        if receipt and receipt.get('status')=='succeeded' and receipt.get('finished_at')==value.get('resolved_at'):
            retry_result=capture_progress.public_request(receipt)
    return {'event_type':'conflict' if conflict else 'failure', 'requires_decision':conflict and active,
            'sync_status':sync_status, 'sync_retry_result':retry_result,
            'sync_kind':label, 'cause':cause, 'error_code':code,
            'http_status':info.get('http_status'), 'upstream_code':info.get('upstream_code'),
            'impact':f'该店铺{label}数据本轮未完成更新；保留已保存数据，未完成区间不推进同步游标。其他店铺独立处理。',
            'next_action':action, 'retry_status':retry, 'next_at':schedule.get('next_at'),
            'last_success_at':schedule.get('last_clean_at'),'retry_request':retry_request,
            'comparison':comparison(workspace, value) if conflict else []}


def inbox(workspace):
    with field_catalog.names_scope(workspace):return _inbox(workspace)


def _inbox(workspace):
    from app import database_resolution as resolution
    from app.database_notice_history import attempts,observe,archives
    from app.database_notification_verifier import tick
    tick(workspace)
    rows=[]
    archived_origins={r.get('origin_id') for r in archives(workspace)}
    conflicts={r.get('shop_id'):(r.get('business_key') or {}).get('order_id') for r in store.list_records('order_capture',workspace) if r.get('status')=='conflict'}
    for kind in SOURCES:
        for value in store.list_records(kind,workspace):
            if (kind=='capture_sync_alert' and value.get('status')=='active' and
                value.get('code')=='ORDER_REVIEW_REQUIRED' and value.get('shop_id') in conflicts and
                (not ((value.get('detail') or {}).get('business_key') or {}).get('order_id') or
                 ((value.get('detail') or {}).get('business_key') or {}).get('order_id')==conflicts[value.get('shop_id')])):continue
            if kind=='order_capture':
                previous_request=store.get(cr.checksum([kind,value['id']]),'database_decision_request',workspace)
                previous_resolution=store.get(cr.checksum([kind,value['id']]),'database_resolution',workspace)
                pending_execution=bool(previous_resolution and not previous_resolution.get('verified') and
                                       (previous_resolution.get('writes_committed') or previous_resolution.get('status')=='applied'))
                if value.get('status')!='conflict' and previous_resolution and previous_resolution.get('verified'):
                    resolution.archive_state(workspace,previous_resolution)
                    continue  # A reused shop capture is not a new order decision.
                if value.get('status')!='conflict' and not value.get('changed_fields') and not previous_request and not previous_resolution:continue
                title='订单同步需要确认';message='变化字段：'+ '、'.join(value.get('changed_fields') or [])
                active=value.get('status')=='conflict' or pending_execution
            elif kind=='affiliate_order_decision':
                active=value.get('status')=='pending'
                title='联盟订单需要确认';message=value.get('message') or value.get('code','联盟订单数据变化')
            elif kind=='financial_decision':
                active=value.get('status') in ('pending','approved_pending_recheck')
                title=value.get('title') or '财务记录需要确认';message=value.get('message') or value.get('code','财务规则未覆盖的情况')
            elif kind in ('summary_sync_alert','service_health_alert'):
                active=value.get('status')=='active'
                title='汇总刷新异常' if kind=='summary_sync_alert' else '后台服务需要检查'
                message=value.get('message') or value.get('code','刷新未完成')
            elif kind=='capture_sync_alert':
                active=value.get('status')=='active'
                title='同步异常';message=value.get('message') or value.get('reason') or '请查看原同步状态'
            else:
                active=bool(value.get('action_required',True))
                current=store.get(value.get('run_id',''),'operation_run',workspace) if value.get('run_id') else None
                if current and (current.get('completion_review') or {}).get('verdict')=='passed':active=False
                title=value.get('title','任务审核需要处理');message=value.get('message','')
            identity=cr.checksum([kind,value['id']])
            request=store.get(identity,'database_decision_request',workspace)
            stored_resolution=store.get(identity,'database_resolution',workspace)
            rows.append({'id':identity,'source_kind':kind,'source_id':value['id'],
                'category':'review' if kind=='agent_notification' else 'sync',
                'title':cr.clean(title),'message':cr.clean(message),'active':active,
                'shop_id':value.get('shop_id'),'business_key':value.get('business_key'),
                'changed_fields':value.get('changed_fields',[]),'run_id':value.get('run_id'),
                'created_at':value.get('created_at') or value.get('updated_at') or 0,
                'source_hash':resolution.source_hash(value),'request':request,
                'source_url':value.get('url') if kind=='agent_notification' else '/?view=database',
                **explain(workspace,kind,value,active),
                'resolution':resolution.public(stored_resolution)})
            prior=rows[-1].get('resolution') or {}
            pending_prior=not prior.get('verified') and (prior.get('writes_committed') or prior.get('status')=='applied')
            saved=stored_resolution or {}
            same_order=(saved.get('order_id') and saved.get('shop_id')==value.get('shop_id') and ((value.get('business_key') or {}).get('order_id') in (None,saved.get('order_id'))))
            keep_prior=(not active and prior.get('verified') and value.get('resolution_plan_id')==prior.get('plan_id')) or (pending_prior and (same_order or value.get('resolution_plan_id')==prior.get('plan_id')))
            if prior and ((prior.get('verified') and value.get('status')=='conflict') or (prior.get('source_hash')!=rows[-1]['source_hash'] and not keep_prior)):
                rows[-1]['resolution']=None
            if keep_prior and pending_prior:
                rows[-1]['business_key']=(saved.get('event_context') or {}).get('business_key') or rows[-1].get('business_key') or ({'order_id':saved['order_id']} if saved.get('order_id') else None)
            rows[-1]['recommended_plan']=resolution.recommendation(rows[-1])
            progress=rows[-1].get('resolution') or {}
            if (progress.get('source_hash')==rows[-1]['source_hash'] and progress.get('status') in ('ready','needs_input')) or (not progress.get('verified') and (progress.get('writes_committed') or progress.get('status')=='applied')):
                rows[-1]['comparison']=progress.get('changes') or []
            from app import order_capture
            comparisons=rows[-1].get('comparison') or []
            from app.order_evidence import record_contexts,contexts_from_records
            contexts=record_contexts(value,workspace) or {}
            full_order=None
            if progress.get('source_hash')==rows[-1]['source_hash'] and progress.get('status') in ('ready','needs_input') and stored_resolution.get('sealed_plan'):
                try:
                    full=order_capture.raw.unseal(stored_resolution['sealed_plan'])
                    contexts=contexts_from_records(full['before'],full['after'])
                    full_order={**contexts[(order_capture.headers.name,None)]['after'],
                                'line_items':[v['after'] for (t,_),v in contexts.items() if t==order_capture.items.name]}
                except (ValueError,KeyError,TypeError):contexts={}
            for change in comparisons:
                if change.get('table') not in order_capture.APPROVED_FIELDS:continue
                entry=contexts.get((change.get('table'),change.get('line_item_id'))) or {}
                check=order_capture.evaluate_change(change.get('table'),entry.get('before'),entry.get('after'),[change['field']],workspace,value.get('shop_id'),complete=bool(entry.get('complete')),order=full_order)
                change['evidence_check']=check
                change['policy']='已批准自动更新' if check['allowed'] else '尚未核验' if check['status']=='missing_evidence' else '本次需确认'
            from app.database_change_plan import group_changes, rules
            rows[-1]['grouped_comparison']=group_changes(rows[-1].get('comparison') or [])
            progress_options=progress.get('rule_options') if progress.get('source_hash')==rows[-1]['source_hash'] and progress.get('status') in ('ready','needs_input') and progress.get('policy_scope_protocol')=='common-evidence-v1' else None
            rows[-1]['rule_options']=progress_options if progress_options is not None else rules(rows[-1]['grouped_comparison'],value.get('shop_id'),workspace,contexts=contexts)
            row=rows[-1]
            if kind in ('financial_decision','affiliate_order_decision'):
                row['rule_options']=[]
                row['error_code']=value.get('code')
                row['cause']=value.get('message') or {'RAW_CONTENT_CHANGED':'同一笔结算流水的内容发生变化。','SKU_PROJECTION_CHANGED':'订单的 SKU 结算明细发生变化。','SKU_NATIVE_STATEMENT_MISMATCH':'结算流水与 SKU 净额不一致。'}.get(value.get('code'),'财务明细需要核对。')
            progress=row.get('resolution') or {}
            if progress.get('verified'):
                # History is an immutable snapshot, never a live editable card.
                state=store.get(row['id'],'database_resolution',workspace)
                if state:resolution.archive_state(workspace,state)
                if value.get('status')!='conflict':rows.pop();continue
            elif progress.get('writes_committed') or progress.get('status')=='applied':
                row['active']=True;row['requires_decision']=True
                if progress.get('status')=='applied':
                    row['resolution']={**progress,'status':'partial','message':'旧执行结果尚未回读核验，请先核验结果。'}
            row['terminal']=False
            row['observation']=observe(workspace,row,value) if row['active'] else None
            generation=progress.get('event_generation') or (row['observation'] or {}).get('generation')
            row['attempts']=attempts(workspace,row['id'],generation) if generation else []
            if row.get('request') and (row['request'].get('source_hash') not in (row['source_hash'],progress.get('source_hash')) or ((row['observation'] or {}).get('previous_event_id') and row['request'].get('created_at',0)<(row['observation'] or {}).get('first_seen_at',0))):row['request']=None
            status=(row.get('resolution') or {}).get('status')
            if row['source_kind'] in ('order_capture','financial_decision','affiliate_order_decision'):
                row['actions']=(['verify'] if status in ('verifying','applying','rechecking') or (progress.get('status')=='applied' and not progress.get('verified')) or (progress.get('writes_committed') and status!='ready') else
                                ['apply','ignore','recheck','keep','custom'] if (row.get('recommended_plan') or {}).get('can_apply') else ['recheck','keep','custom'])
                if status in ('partial','failed') and progress.get('writes_committed'):row['actions']=['verify','recheck','custom']
            else:row['actions']=['keep','custom'] if row.get('requires_decision') else []
            if kind in ('financial_decision','affiliate_order_decision'):
                row['actions']=[a for a in row['actions'] if a!='ignore']
                if value.get('status')!='pending':row['actions']=['keep']
            if progress.get('writes_committed'):row['actions']=['verify']
            if progress.get('writes_committed') and (progress.get('checks') or {}).get('data_verified') and (progress.get('checks') or {}).get('rule_saved') and not (progress.get('checks') or {}).get('rule_loaded') and not progress.get('verified'):
                row['actions'].append('cancel_rule')
            if not row['active']:
                row['actions']=[]
                if row['id'] in archived_origins:
                    rows.pop();continue
                if not progress.get('verified'):
                    from app.database_notice_history import archive
                    row['resolution']={'status':'source_closed','verified':True,'verified_at':value.get('resolved_at') or value.get('updated_at') or time.time(),
                        'plan_id':'source-closed:'+str(value.get('resolved_at') or value.get('updated_at') or value.get('status')),
                        'message':'原事件已结束，本入口未执行额外数据修改。','checks':{'source_closed':True}}
                    archive(workspace,row)
                    rows.pop()
    live=[r for r in rows if r['active']]
    historical=archives(workspace)
    historical_ids={h.get('origin_id') for h in historical}
    rows=live+historical+[r for r in rows if not r['active'] and r['id'] not in historical_ids]
    for r in rows:
        if not r['active']:r.update(terminal=True,actions=[],can_act=False)
    rows.sort(key=lambda v:v.get('archived_at') or v.get('created_at') or 0,reverse=True)
    return {'items':rows,'pending_count':sum(v['active'] for v in rows),'retrieved_at':time.time()}


def request(workspace,key,source_hash,choice,note):
    current=next((v for v in inbox(workspace)['items'] if v['id']==key),None)
    if not current:
        from app.database_notice_history import archives
        if any(r.get('origin_id')==key for r in archives(workspace)):raise ValueError('此事件已归档，不能再次执行')
        raise LookupError('通知不存在')
    if not current.get('requires_decision',True):raise ValueError('同步故障无需提交数据更新决定，请查看失败原因和调度状态')
    if (current.get('resolution') or {}).get('writes_committed'):raise ValueError('已提交，请先核验结果')
    if not current['active'] or current['source_hash']!=source_hash:raise ValueError('原事件已变化，请刷新后确认')
    from app import database_requests
    from uuid import uuid4
    if choice=='custom' and not note.strip():raise ValueError('请先填写你的处理方案')
    proposal=database_requests.interpret(note,current.get('shop_id') if current.get('source_kind')=='order_capture' else None) if choice=='custom' else None
    status='awaiting_rule_confirmation' if proposal and proposal['type']=='allow_field' else 'needs_review' if choice=='custom' else 'requested'
    message=('已收到你的方案，请核对下方字段和店铺后点击确认启用；目前规则未改变。' if status=='awaiting_rule_confirmation' else
             '已保存你的方案，但还没有执行；下方会显示原文和待补充事项。' if choice=='custom' else
             '已选择保留原值，本次不会更新数据。' if choice=='keep' else '已收到重新核验要求。')
    value={'id':key,'request_id':str(uuid4()),'proposal':proposal,'message':message,'source_kind':current['source_kind'],'source_id':current['source_id'],
           'source_hash':source_hash,'choice':choice,'note':cr.clean(note),'created_at':time.time(),
           'status':status,'applied':False}
    with store.db(write=True) as conn:
        store.put(conn,'database_decision_request',value,workspace)
        historical={**value,'id':cr.checksum([key,source_hash,choice,value['note']]),'notification_id':key}
        if not store.get(historical['id'],'database_decision_history',workspace,conn):
            store.put(conn,'database_decision_history',historical,workspace)
    return value
