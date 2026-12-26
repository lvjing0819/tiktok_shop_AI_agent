"""One evidence contract for sync, suggestions and consumer capability checks."""
import json
from cryptography.fernet import InvalidToken
from pathlib import Path
from app import order_ledger as raw

REGISTRY=json.loads(Path(__file__).with_name('order_checks.json').read_text())
VERSION=REGISTRY['version']
CANCEL=set(REGISTRY['checks']['cancel']['targets'])
DIRECT={t:frozenset(v) for t,v in REGISTRY['common']['direct_fields'].items()}


def preserve_when_absent(table,field,after):
    return field in REGISTRY['common'].get('optional_preserve_when_absent',{}).get(table,[]) and field not in after


def preserve_empty_tracking(before,after):
    if before.get('tracking_number') not in (None,'') or after.get('tracking_number') not in (None,''):
        return after
    result=dict(after)
    if 'tracking_number' in before:
        result['tracking_number']=before['tracking_number']
    else:
        result.pop('tracking_number',None)
    return result


def changed_fields(table,before,after):
    after=preserve_empty_tracking(before,after)
    return sorted(f for f in set(before)|set(after) if before.get(f)!=after.get(f) and not preserve_when_absent(table,f,after))


def requirements(table,fields,rule=None):
    checks=REGISTRY['checks'];required=set(fields)
    required.update(checks['identity']['fields'].get(table,[]))
    if rule:required.update(rule.get('guards',{}))
    if set(fields)&CANCEL:required.update(k for k in checks['cancel']['requires'] if not k.startswith('rule.'))
    return sorted(required)


def inspect(table,before,after,fields,rule=None,*,complete=True):
    """Absence in a complete API result is recorded as absence, never invented null."""
    from app.field_catalog import label
    missing=[]
    if not complete or not isinstance(before,dict) or not isinstance(after,dict):
        missing.append({'field':'complete_snapshot','name':'完整前后记录','source':'original_and_official_api'})
    else:
        for f in requirements(table,fields,rule):
            if f not in after and not preserve_when_absent(table,f,after):missing.append({'field':f,'name':label(table,f),'source':'official_api'})
        for f in REGISTRY['checks']['identity']['fields'].get(table,[]):
            if f not in before:missing.append({'field':f,'name':label(table,f),'source':'original_record'})
    if not missing and complete:
        identity=REGISTRY['checks']['identity']['fields'].get(table,[])
        if any(before[f]!=after[f] for f in identity):
            return {'status':'identity_conflict','check_version':VERSION,'required_fields':requirements(table,fields,rule),
                'missing':[],'message':'记录身份不一致，需要专项核对；不能生成自动更新规则。'}
    return {'status':'missing_evidence' if missing else 'evidence_complete','check_version':VERSION,
        'required_fields':requirements(table,fields,rule),'missing':missing,
        'message':('尚未核验：缺少'+ '、'.join(dict.fromkeys(m['name'] for m in missing))+'；请重新查询补齐。') if missing else '所需证据已取得；业务条件另行判断。'}


def evidence(before,after,workspace,shop_id,oid,read_at):
    return {'protocol':VERSION,'workspace':workspace,'shop_id':shop_id,'order_id':oid,
        'read_at':read_at,'source':'official_order_api','before_complete':True,'after_complete':True,
        'before':before,'after':after}


def record_contexts(value,workspace=None):
    """Validate complete context against the SAME stored conflict, never splice old/new API reads."""
    if not value.get('sealed_context'):return None
    try:
        full=raw.unseal(value['sealed_context']);delta=raw.unseal(value['sealed_conflict'])
        if workspace is not None and full.get('workspace')!=workspace:return None
        if full.get('protocol')!=VERSION or full.get('shop_id')!=value.get('shop_id') or full.get('business_key')!=value.get('business_key') or full.get('table')!=value.get('table'):return None
        before,after=full['before'],full['after']
        if not full.get('complete') or not isinstance(before,dict) or not isinstance(after,dict):return None
        for side,record in (('before',before),('after',after)):
            if any(record.get(f)!=delta.get(side,{}).get(f) for f in value.get('changed_fields',[])):return None
        identity=(value.get('business_key') or {}).get('order_id' if value['table']=='platform_order_headers_v1' else 'line_item_id')
        if not identity or before.get('id')!=identity or after.get('id')!=identity:return None
        key=(value['table'],(value.get('business_key') or {}).get('line_item_id'))
        return {key:{'before':before,'after':after,'complete':True}}
    except (InvalidToken,ValueError,KeyError,TypeError):return None


def contexts_from_records(before,after):
    old={(r['table'],r['line_item_id']):r['value'] for r in before}
    return {(r['table'],r['line_item_id']):{'before':old.get((r['table'],r['line_item_id'])),
        'after':r['value'],'complete':(r['table'],r['line_item_id']) in old} for r in after}


def capability_values(rule):
    """Synthetic inputs test program support; they are not order evidence."""
    values={f:123 if t in ('timestamp','number') else True if t=='boolean' else '测试值' for f,t in rule['types'].items()}
    values.update(rule.get('guards',{}))
    for f in requirements(rule['table'],rule['fields'],rule):
        values.setdefault(f,123 if f.endswith('_time') else '测试标识')
    return values
