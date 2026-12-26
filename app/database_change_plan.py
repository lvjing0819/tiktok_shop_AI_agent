"""Group display-only differences and describe existing/proposed field policies."""
from app import order_capture as orders, order_ledger as raw


def group_changes(changes):
    grouped={}
    def empty(value):return None if value in (None,'') else value
    for change in changes:
        safe=change.get('before_known') and change.get('after_known')
        before_presence=change.get('before_present')
        if change['field']=='tracking_number' and change.get('before') in (None,'') and change.get('policy')=='已批准自动更新':before_presence='permitted_empty'
        key=raw.digest([change['field'],empty(change.get('before')),empty(change.get('after')),
                        before_presence,change.get('after_present'),
                        None if safe else [change.get('table'),change.get('line_item_id')]])
        source={'table':change.get('table'),'line_item_id':change.get('line_item_id'),
                'label':'订单' if change.get('table')==orders.headers.name else '商品明细 '+str(change.get('line_item_id') or '未记录') if change.get('table')==orders.items.name else '联盟达人订单' if 'affiliate' in (change.get('table') or '') else 'SKU 财务汇总' if 'sku' in (change.get('table') or '') else '财务原始记录',
                'before':change.get('before'),'after':change.get('after'),'before_present':change.get('before_present'),'after_present':change.get('after_present')}
        if key not in grouped:
            grouped[key]={**change,'id':key,'sources':[],'policy':'已批准自动更新'}
        row=grouped[key];row['sources'].append(source)
        if change.get('policy')!='已批准自动更新':row['policy']='本次需确认'
        row['before_presence_mixed']=len({s.get('before_present') for s in row['sources']})>1
    result=list(grouped.values())
    values={}
    for row in result:
        if row.get('after_known'):values.setdefault(row['field'],set()).add(raw.digest(empty(row.get('after'))))
    for row in result:
        shared=any(c['field']==row['field'] and any(s.get('table')==orders.headers.name for s in c['sources']) for c in result)
        row['inconsistent']=row['field'] in {'tracking_number','rts_time'} and shared and len(values.get(row['field'],[]))>1
    return result



def rules(changes, shop_id, workspace=None, context=None, contexts=None):
    from app import field_catalog as catalog,field_rules
    result=[];handled=set()
    from app.order_evidence import inspect
    contexts=contexts or {}
    header=contexts.get((catalog.ORDER,None)) or {}
    context=header.get('after') if header.get('complete') else {}
    context=context or {}
    from app.order_evidence import CANCEL
    cancelled=CANCEL
    bundle=any(c['field'] in cancelled and c.get('policy')!='已批准自动更新' for c in changes)
    if bundle and header.get('complete') and context.get('status')=='CANCELLED' and all(context.get(f) not in (None,'') for f in cancelled):
        definition=field_rules.propose(catalog.ORDER,sorted(cancelled),context,{'status':'CANCELLED','cancellation_initiator':context['cancellation_initiator']})
        desc=field_rules.describe(definition)
        result.append({'id':definition['id'],'field':'cancel_reason','kind':'proposal',**desc,'definition':definition,
            'selectable':True,'tables':[catalog.ORDER],'fields':sorted(cancelled),'workspace':workspace,'shop_id':'ALL','scope':'workspace'})
        handled.update(cancelled)
    for field in dict.fromkeys(c['field'] for c in changes):
        if field in handled:continue
        rows=[c for c in changes if c['field']==field]
        table=rows[0].get('table') or catalog.ORDER
        label=catalog.label(table,field)
        tables=sorted({s.get('table') for c in rows for s in c.get('sources',[]) if s.get('table')}|{c['table'] for c in rows if c.get('table')})
        base={'field':field,'label':label,'tables':tables or [table],'fields':[field],'workspace':workspace,'shop_id':'ALL','scope':'workspace'}
        if table not in orders.APPROVED_FIELDS:
            result.append({**base,'id':table+':'+field,'kind':'review','selectable':False,
                'summary':'财务原始记录需核查流水身份与调整来源，不适用订单自动更新规则。',
                'condition':'原始财务数据发生变化','action':'查看财务原始证据后提出处理要求',
                'exceptions':'不按订单规则覆盖财务原文。'})
            continue
        required_checks=[]
        for row in rows:
            for source in row.get('sources') or [row]:
                target_table=source.get('table') or table
                entry=contexts.get((target_table,source.get('line_item_id'))) or {}
                required_checks.append(inspect(target_table,entry.get('before'),entry.get('after'),[field],complete=bool(entry.get('complete'))))
        missing=[check for check in required_checks if check['status']!='evidence_complete']
        if missing:
            check=missing[0]
            result.append({**base,'id':table+':'+field+':evidence','kind':'evidence' if check['status']=='missing_evidence' else 'review','selectable':False,
                'summary':check['message'],'condition':'所需证据尚未取得','action':'重新查询完整订单后再核验',
                'exceptions':'缺少证据时不作业务判断，不修改数据。','evidence_check':check})
            continue
        if any(c.get('inconsistent') for c in rows):
            result.append({**base,'id':field,'kind':'review','summary':'来源新值不一致，建议先核对，暂不自动覆盖。','selectable':False,'condition':'同一字段不同来源值不一致','action':'保留原值并通知确认','exceptions':'核对完成后重新生成方案。'});continue
        if all(c.get('policy')=='已批准自动更新' for c in rows):
            result.append({**base,'id':field,'kind':'existing','summary':'仅空值补全，已有运单号替换或清空仍需确认。' if field=='tracking_number' else label+'已有自动更新规则。','selectable':False,'condition':'符合已批准更新条件','action':'按已有规则同步','exceptions':'条件不满足时交给用户确认。'});continue
        meta=catalog.spec(table,field)
        if meta['category'] in ('identity','sensitive','immutable_finance') or field in ('tracking_number','status'):
            message={'identity':'标识字段变化需核对记录身份，不能自动改写。','sensitive':'敏感值已脱敏，需通过授权入口核对，不能直接自动覆盖。','immutable_finance':'财务原始记录保持不可覆盖，需核查流水身份与调整来源。'}.get(meta['category'],'沿用既有条件；本次超出条件，需要逐次确认。')
            result.append({**base,'id':field,'kind':'review','summary':message,'selectable':False,'condition':'发生超出既有规则的变化','action':'保留原值并通知确认','exceptions':'用户核对后仅处理本次确切变化。'});continue
        # The same typed proposal builder is used for every mutable field.
        for target in tables or [table]:
            relevant=[c for c in rows if c.get('table')==target or any(s.get('table')==target for s in c.get('sources',[]))]
            example=relevant[0] if relevant else rows[0]
            matching_sources=[s for row in relevant for s in (row.get('sources') or [row]) if s.get('table')==target]
            source=matching_sources[0] if matching_sources else example
            entry=contexts.get((target,source.get('line_item_id'))) or {}
            after=entry.get('after') or {}
            guards={'status':'CANCELLED','cancellation_initiator':context.get('cancellation_initiator')} if field in cancelled else None
            try:
                if field not in after or after[field] is None:raise ValueError('平台未返回有效新值，本次需单独确认，不新增自动清空规则。')
                definition=field_rules.propose(target,[field],after,guards)
                if definition['mode']=='fill_empty' and example.get('before') not in (None,''):raise ValueError('已有金额或关联信息发生变化，建议逐次确认。')
                desc=field_rules.describe(definition)
                result.append({**base,'id':definition['id'],'kind':'proposal',**desc,'definition':definition,'tables':[target],'selectable':True})
            except ValueError as exc:
                result.append({**base,'id':target+':'+field,'kind':'review','summary':str(exc),'condition':'字段结构或当前变化需要专项确认','action':'本次核对后更新；后续仍通知确认','exceptions':'未确认不写入','selectable':False})
    for option in result:
        option['field_names']=[{'field':f,'name':catalog.label(option['tables'][0],f)} for f in option.get('fields',[])]
    return result
