"""Explicit, narrowly supported user rule proposals. Never execute arbitrary prose."""
import re
import time
from app import store, completion_review as cr


def interpret(note, shop_id):
    text=re.sub(r'[\s，,。；;：:]','',note.strip())
    # Only an unambiguous full sentence for this field is recognized. Everything
    # else remains an explicit request for a human, never a model-authored write.
    from app.field_catalog import NAMES,spec,ORDER
    ending=r'(?:可以变动|允许更新|允许自动更新|可以自动更新)(?:不需要询问|不用询问|无需确认)?'
    for field,name in NAMES.items():
        prefix='(?:'+re.escape(name)+')?(?:'+re.escape(field)+'|'+re.escape(name)+')'
        if shop_id and re.fullmatch(prefix+ending,text,re.I):
            if spec(ORDER,field)['category'] in ('identity','sensitive') or field in ('status','tracking_number'):
                return {'type':'manual','summary':name+'受身份、隐私或现有条件保护，不能按这段文字新增任意覆盖规则。','impact':'未更新数据或扩大规则。'}
            return {'type':'allow_field','field':field,'label':name,'shop_id':shop_id,
                'summary':name+'的自动更新建议将按实际数据类型和例外条件生成，确认后生效。',
                'impact':'确认后适用于当前工作区全部国家及店铺；仅限所展示字段和条件。'}
    return {'type':'manual','summary':'已记录你的原文，但尚不能将它转换成可执行操作，需要补充具体处理方案。',
            'impact':'未修改数据或自动更新规则。'}


def confirm(workspace,key,source_hash,request_id):
    from app import database_resolution
    with store.db() as conn:database_resolution.current(workspace,key,source_hash,conn)
    raise ValueError('请在当前方案中勾选新规则，再确认执行；保存文字不会启用规则。')
