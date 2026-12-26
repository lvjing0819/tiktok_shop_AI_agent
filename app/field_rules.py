"""Typed generic field-policy proposals and the same constrained runtime evaluator."""
import math
from decimal import Decimal,InvalidOperation
from app import field_catalog as catalog, completion_review as cr
from app.order_evidence import CANCEL,REGISTRY

TABLES={catalog.ORDER,catalog.ITEM}
MODES={'follow_platform','fill_empty','matched_cancellation'}


def cancellation_rules():
    return [{'id':'matched-cancellation-v1:'+table,'table':table,'mode':'matched_cancellation',
             'fields':list(types),'types':types,'guards':{}}
            for table,types in [(catalog.ORDER,{'cancel_reason':'string','cancel_time':'timestamp','cancellation_initiator':'string'}),
                                (catalog.ITEM,{'cancel_reason':'string','cancel_user':'string'})]]


def matching_cancellation(order):
    if not order or order.get('status')!='CANCELLED':return False
    reason=order.get('cancel_reason');who=order.get('cancellation_initiator');stamp=order.get('cancel_time')
    lines=order.get('line_items')
    return (who in REGISTRY['checks']['matched_cancellation']['initiators']
            and isinstance(reason,str) and bool(reason.strip()) and valid_value('timestamp',stamp) and bool(stamp) and stamp>0
            and isinstance(lines,list) and bool(lines)
            and all(isinstance(line,dict) and line.get('cancel_user')==who and line.get('cancel_reason')==reason for line in lines))


def value_type(field,value):
    if field.endswith(('_time','_at')):return 'timestamp'
    if value is None:return 'unknown'
    if isinstance(value,bool):return 'boolean'
    if isinstance(value,(int,float)):return 'number'
    if isinstance(value,str):return 'string'
    return 'structured'


def valid_value(kind,value):
    if value is None:return True
    if kind=='timestamp':return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) and 0<=value<1e12
    if kind=='number':return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)
    if kind=='string':return isinstance(value,str)
    if kind=='boolean':return isinstance(value,bool)
    if kind=='object':return isinstance(value,dict)
    return False


def validate(rule):
    if not isinstance(rule,dict) or set(rule)-{'id','table','fields','mode','types','guards'}:raise ValueError('规则结构不受支持')
    table=rule.get('table');fields=rule.get('fields')
    if table not in TABLES or not isinstance(fields,list) or not fields or len(set(fields))!=len(fields):raise ValueError('规则表或字段无效')
    if rule.get('mode') not in MODES:raise ValueError('规则动作不受支持')
    if rule['mode']=='matched_cancellation':
        if rule not in cancellation_rules():raise ValueError('取消规则必须完整匹配订单与明细')
        return rule
    for field in fields:
        if not isinstance(field,str) or '.' in field or '[' in field:raise ValueError('嵌套字段需按整体结构逐次确认')
        meta=catalog.spec(table,field)
        if meta['category'] in ('identity','sensitive','immutable_finance'):raise ValueError('标识或敏感字段不能新增自动覆盖规则')
        if field=='tracking_number':raise ValueError('运单号沿用既有空值补全规则，不能通过新规则替换或清空')
        if meta['category']=='money' and rule['mode']!='fill_empty':raise ValueError('金额字段已有值变化必须逐次确认')
        if field=='status':raise ValueError('订单状态沿用既有状态校验，不添加任意回退规则')
        if (rule.get('types') or {}).get(field) not in {'timestamp','number','string','boolean'}:raise ValueError('字段类型尚未支持自动执行')
    for key,val in (rule.get('guards') or {}).items():
        if key not in {'status','cancellation_initiator'} or not isinstance(val,str):raise ValueError('规则触发条件不受支持')
    if bool(set(fields)&CANCEL):
        if table!=catalog.ORDER or rule.get('guards',{}).get('status')!=REGISTRY['checks']['cancel']['guards']['status'] or not rule.get('guards',{}).get('cancellation_initiator'):
            raise ValueError('取消信息必须绑定平台已取消状态及实际发起方')
    return rule


def legacy_rule():
    return {'id':'headers:collection_due_time','table':catalog.ORDER,'fields':['collection_due_time'],
        'mode':'follow_platform','types':{'collection_due_time':'timestamp'},'guards':{}}


def effective(policy):
    rules=list(policy.get('rules') or [])
    if 'collection_due_time' in policy.get('fields',[]) and not any(r.get('id')=='headers:collection_due_time' for r in rules):rules.append(legacy_rule())
    for rule in rules:validate(rule)
    return rules


def matches(rule,table,before,after,order=None):
    validate(rule)
    if rule['table']!=table:return False
    if rule['mode']=='matched_cancellation':
        if not matching_cancellation(order):return False
        records=[order] if table==catalog.ORDER else order['line_items']
        return any(row.get('id')==after.get('id') and all(row.get(k)==after.get(k) for k in rule['fields']) for row in records)
    if any(after.get(k)!=v for k,v in rule.get('guards',{}).items()):return False
    if bool(set(rule['fields'])&CANCEL):
        from app.order_evidence import requirements
        if any(after.get(f) in (None,'') for f in requirements(table,rule['fields'],rule)):return False
    for field in rule['fields']:
        value=after.get(field)
        if not valid_value(rule['types'][field],value):return False
        if rule['mode']=='fill_empty' and field=='collection_due_time':
            if type(value) is not int or value<=0:return False
        if rule['mode']=='fill_empty' and not (before.get(field) in (None,'') and value not in (None,'')):return False
        if rule.get('guards') and value in (None,''):return False
    return True


def permitted(policy,table,before,after,fields,order=None):
    allowed=set()
    for rule in effective(policy):
        if matches(rule,table,before,after,order):allowed.update(set(rule['fields'])&set(fields))
    return allowed


def propose(table,fields,after,guards=None):
    types={f:value_type(f,after.get(f)) for f in fields}
    mode='fill_empty' if any(catalog.spec(table,f)['category']=='money' or (f.endswith('_id') and f not in catalog.IDENTITY) or f.startswith('payment_method') or f=='paid_time' for f in fields) else 'follow_platform'
    rule={'table':table,'fields':fields,'mode':mode,'types':types,'guards':guards or {}}
    rule['id']='headers:collection_due_time' if table==catalog.ORDER and fields==['collection_due_time'] else 'field:'+cr.checksum(rule)[:24]
    validate(rule)
    return rule


def describe(rule):
    names='、'.join(catalog.label(rule['table'],f) for f in rule['fields'])
    condition=('原值为空且平台返回有效新值' if rule['mode']=='fill_empty' else '平台字段发生变化且类型有效')
    if rule['mode']=='matched_cancellation':condition='买家或系统取消，订单已取消、原因和时间完整，全部明细的发起方和原因与订单一致'
    if rule.get('guards'):condition+='；'+ '、'.join(catalog.label(rule['table'],k)+'='+({'CANCELLED':'已取消','SYSTEM':'系统','BUYER':'买家','SELLER':'卖家'}.get(v,v))+'（'+v+'）' for k,v in rule['guards'].items())+'；所选字段及条件完整且不清空'
    return {'field_names':[{'table':rule['table'],'field':f,'name':catalog.label(rule['table'],f)} for f in rule['fields']],'label':names,'summary':names+('仅自动补全空值，已有值变化仍需确认。' if rule['mode']=='fill_empty' else '按平台有效值更新并保留修改历史。'),
        'condition':condition,'action':'同步平台值并保留加密前后历史','exceptions':'身份不一致、条件不满足或数据类型变化时，保留原值并通知确认。'}
