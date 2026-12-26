"""Read-only model roles. The scheduled entry point can preview and audit, never apply."""
import asyncio
import json
import logging
import re
import time
from uuid import uuid4
from sqlalchemy import select, func, or_
from app import store, completion_review as cr, model, prompt_security as ps, order_ledger as raw
from app.conflict_domains import TITLES
from app.database_notice_history import write_state


def freeze(state,effect,rules):
    context=state['event_context']
    state.update(review=None,review_pending=False,review_ticket=None,review_until=0)
    state['review_brief']=cr.brief(
        '核验用户确认的'+TITLES[context['source_kind']]+'处理结果。仅检查本笔，不判断整店同步。',
        '核对目标指纹、逐项数据库回读及本次规则加载结果。未选规则时无需加载证明。',
        parameters=dict(plan=state['plan_id'],target=raw.digest(effect),action=state['action'],
                        rule_ids=rules,fields=sorted({r['field'] for r in state.get('changes',[])})))


def safe_diff(r):
    field=re.sub(r'\d{6,}','#',r['field']).split('.')[-1]
    result={'字段':field,'策略':r.get('policy')}
    if re.fullmatch(r'[a-z_]*(?:amount|status|quantity|_time)',field):
        for key in ('before','after'):
            v=r.get(key)
            if isinstance(v,(int,float)) or isinstance(v,str) and re.fullmatch(r'-?\d{1,15}(?:\.\d+)?|[A-Z_]{1,48}',v):
                result[key]=v
    return result


def advise(w,key):
    state=store.get(key,'database_resolution',w)
    if not state or state.get('writes_committed') or state.get('status') not in ('ready','needs_input','failed'):return
    ctx=state['event_context']
    differences=[safe_diff(child) for row in state.get('changes',[]) for child in (row.get('children') or [row])]
    fields={v['字段'] for v in differences}
    history=[x for x in store.list_records('database_notice_archive',w) if x.get('source_kind')==ctx['source_kind']
        and x.get('shop_id')==ctx.get('shop_id') and (x.get('resolution') or {}).get('status')=='applied'
        and any(safe_diff(item)['字段'] in fields for row in x.get('grouped_comparison') or [] for item in row.get('children') or [row])]
    facts={'本店相同字段曾确认次数（不代表本次授权）':len(history),'差异总数':len(differences),'类型':TITLES[ctx['source_kind']],'核验':state.get('message'),'可单次更新':bool(state.get('can_apply')),
           '变化':differences[:40],
           '可选公共规则':[r['label'] for r in state.get('rule_options',[]) if r.get('selectable')],
           '用户要求':ps.clean((state.get('decision_request') or {}).get('note',''))}
    try:
        if model.mode()!='bailian':raise ValueError()
        response=model.message([{'role':'system','content':'你是数据库只读 AI 助手。用简短中文解释变化、影响和建议，最多120字。仅依据提供的证据，不推测原因。只可建议允许的操作，缺证据建议保留并说明下一步。不得声称已执行或批准。'+ps.RULES},
            {'role':'user','content':ps.data('database_conflict',facts,limit=12000)}])
        text=cr.clean(response.get('content'))
        if not isinstance(text,str) or not text.strip() or response.get('tool_calls'):raise ValueError()
        advice={'status':'ready','text':text.strip()[:500]}
    except Exception:
        advice={'status':'unavailable','text':'AI 分析暂不可用，可重新查询。请以实际差异和系统核验结果为准。'}
    with store.db(write=True) as c:
        latest=store.get(key,'database_resolution',w,c)
        if latest and latest.get('attempt_id')==state['attempt_id'] and not latest.get('writes_committed'):
            latest['analysis']=advice
            store.put(c,'database_resolution',latest,w)


def gate(c,w,state,effect,checks):
    brief=state.get('review_brief')
    if not cr.valid_brief(brief) or brief['parameters']['target']!=raw.digest(effect):
        raise ValueError('执行前审核单缺失或目标已变化，请人工核对。')
    report=state.get('review') or {}
    if report.get('verdict')=='passed' and report.get('brief_hash')==brief['hash']:
        return True
    state.update(status='verifying',verified=False,checks=checks,review_pending=True,verification_blocked=True,
                 message='已回读数据，等待审核 Agent 核验。',warning=None,updated_at=time.time())
    write_state(c,w,state)
    return False


def readback(c,w,state):
    """A fresh database read in the reviewer transaction, independent of executor claims."""
    from app import database_resolution as dr, conflict_domains as domains
    from app.order_policy_runtime import rule_status
    s,oid=state['shop_id'],state['order_id']
    effect=raw.unseal(state['sealed_effect'])
    brief=state['review_brief']
    if not cr.valid_brief(brief) or brief['parameters']['target']!=raw.digest(effect):
        raise ValueError('目标校验失败')
    expected_rules=brief['parameters']['rule_ids']
    if expected_rules!=state.get('adopted_rule_ids',[]):raise ValueError('规则范围变化')
    target=state.get('rule_target_version')
    if expected_rules and not target:raise ValueError('缺少规则版本')
    if target and rule_status(c,w,s,target)!='loaded':raise ValueError('规则未加载')
    if isinstance(effect,dict):
        if not domains.matches(c,w,state,effect):raise ValueError('数据已变化')
        compared=len(effect['after'])
    else:
        saved={(r['table'],r['line_item_id']):r['value'] for r in dr.records(c,w,s,oid)}
        side='before' if state['checks'].get('ignored') else 'after'
        compared=0
        for r in effect:
            row=saved[(r['table'],r['line_item_id'])]
            for f,v in r[side].items():
                if raw.digest(row.get(f))!=raw.digest(v):raise ValueError('数据已变化')
                compared+=1
    return dict(plan=state['plan_id'],target=raw.digest(effect),matched_items=compared,
                actual_readback_matches=True,checks=state['checks'],rule_ids=expected_rules,
                action=brief['parameters']['action'])


def audit(w,key):
    from app.database_resolution import verify
    ticket=str(uuid4())
    with store.db(write=True) as c:
        state=store.get(key,'database_resolution',w,c)
        if not state or not state.get('review_pending') or state.get('review_until',0)>time.time():return
        brief=state['review_brief']
        state.update(review_ticket=ticket,review_until=time.time()+180)
        store.put(c,'database_resolution',state,w)
    try:
        with store.db() as c:proof=readback(c,w,state)
    except Exception:
        report=cr.outcome(brief,'insufficient_evidence','审核回读与目标不符，请核对数据或规则加载状态。')
    else:
        try:
            report=cr.review(brief,{'database':{'data':{'scope':'单笔数据库回读'},'evidence':[proof]}})
        except Exception:
            report=cr.outcome(brief,'unavailable','审核服务暂不可用，请重试核验。')
    with store.db(write=True) as c:
        latest=store.get(key,'database_resolution',w,c)
        if not latest or latest.get('review_ticket')!=ticket or not latest.get('review_pending'):return
        cr.record(c,w,'database:'+state['plan_id'],report,notify=False)
        passed=report['verdict']=='passed' and report['brief_hash']==brief['hash']
        latest.update(review=report,review_pending=False,review_ticket=None,review_until=0,
                      verification_blocked=not passed,updated_at=time.time())
        if not passed:latest.update(status='partial',message='审核未通过或证据不足，请重试核验。不会重复写入。',warning=report['summary'])
        write_state(c,w,latest)
    if passed:return verify(w,key)


def tick():
    from app import database_resolution as dr
    with store.db() as c:
        cols=store.records.c
        stmt=select(cols.shop,cols.kind,cols.payload).where(cols.kind.in_([*TITLES,'database_resolution']))
        if c.dialect.name=='sqlite':
            stmt=stmt.where(or_(func.json_extract(cols.payload,'$.status').in_(['pending','conflict']),
                                func.json_extract(cols.payload,'$.review_pending')==1))
        rows=[(w,k,json.loads(p)) for w,k,p in c.execute(stmt)]
    for w,k,v in rows:
        if k=='database_resolution' and v.get('review_pending'):
            try:audit(w,v['id'])
            except Exception:logging.getLogger(__name__).warning('database_conflict_audit_pending')
    pending={'order_capture':'conflict','financial_decision':'pending','affiliate_order_decision':'pending'}
    for w,k,v in rows:
        if k not in pending or v.get('status')!=pending[k]:continue
        key=cr.checksum([k,v['id']])
        expected=dr.source_hash(v)
        previous=store.get(key,'database_resolution',w) or {}
        if previous.get('source_hash')==expected or previous.get('writes_committed') and not previous.get('verified'):continue
        try:asyncio.run(dr.act(w,key,expected,'recheck',automatic=True))
        except (LookupError,ValueError):continue
        return


def run():
    while True:
        try:tick()
        except Exception:logging.getLogger(__name__).warning('database_conflict_worker_failed')
        time.sleep(10)
