"""Workspace-scoped inspection and explicit retry of existing enabled schedules."""
import time
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from app.completion_review import checksum
from app import store, capture_scheduler as scheduler, capture_progress


def request_version(row):
    return checksum({k:row.get(k) for k in ('id','shop_id','kind','status','enabled','next_at','updated_at','attempt_started_at','retry_request_id')})

class RetryRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    schedule_id:str=Field(min_length=1,max_length=100)
    version:str=Field(min_length=1,max_length=100)


def router(scope):
    r = APIRouter(prefix='/api/database-sync', tags=['Database sync'])

    @r.get('/status')
    def status(workspace=Depends(scope)):
        now = time.time()
        services = store.list_records('capture_service', scheduler.SYSTEM)
        running = any(s.get('enabled') and now - s.get('heartbeat_at', 0) < 60 for s in services)
        rows = [{k: v for k, v in row.items() if k not in ('owner', 'token', 'recovered_start')}
            for row in store.list_records('capture_schedule', workspace)]
        return {'service_running': running, 'timezone': 'Asia/Shanghai', 'schedules': rows,
            'alerts': [a for a in store.list_records('capture_sync_alert', workspace) if a['status'] == 'active']}

    @r.post('/retry')
    def retry(body:RetryRequest,workspace=Depends(scope)):
        now=time.time()
        with store.db(write=True) as conn:
            cfg=store.get(body.schedule_id,'capture_schedule',workspace,conn)
            if not cfg:raise HTTPException(404,'当前工作区没有此同步任务')
            if request_version(cfg)!=body.version:raise HTTPException(409,'同步状态已变化，请刷新后再确认')
            if cfg.get('kind') not in ('orders','finance','affiliate'):raise HTTPException(409,'此任务类型不支持同步重试')
            if not cfg.get('enabled'):raise HTTPException(409,'此任务未启用，不能通过重试改变设置')
            if cfg.get('status')=='blocked':raise HTTPException(409,'请先处理阻塞事项；重试不会绕过数据确认规则')
            active=cfg.get('status')=='running' and cfg.get('lease_until',0)>now
            if active:return {'status':'running','message':'此任务正在同步，无需重复启动。','schedule_id':cfg['id']}
            info=capture_progress.snapshot(workspace,cfg,now)
            if not info['retry_available']:raise HTTPException(409,info['retry_unavailable_reason'] or '当前不能重试')
            old=store.get(cfg.get('retry_request_id',''),'capture_retry_request',workspace,conn)
            if old and old.get('status') in capture_progress.PENDING:
                return {'status':'queued','message':'本次重试已在等待执行，请查看进度，无需重复提交。','request_id':old['id'],'schedule_id':cfg['id']}
            request={'id':str(uuid4()),'schedule_id':cfg['id'],'shop_id':cfg['shop_id'],'kind':cfg['kind'],
                     'status':'queued','requested_at':now,'message':'重试已排队，尚未开始读取平台数据。'}
            store.put(conn,'capture_retry_request',request,workspace)
            cfg['retry_request_id']=request['id']
            queued=isinstance(cfg.get('next_at'),(int,float)) and cfg['next_at']<=now
            if not queued:cfg.update(next_at=now,status='retry')
            store.put(conn,'capture_schedule',cfg,workspace)
        return {'status':'queued' if queued else 'scheduled','message':request['message'],
                'request_id':request['id'],'schedule_id':cfg['id']}

    @r.get('/progress')
    def progress(shop_id:str,kind:str,workspace=Depends(scope)):
        if kind not in scheduler.KINDS:raise HTTPException(422,'只支持订单或财务同步')
        rows=[s for s in store.list_records('capture_schedule',workspace) if s.get('shop_id')==shop_id and s.get('kind')==kind]
        if not rows:raise HTTPException(404,'当前工作区没有此店铺的同步计划')
        cfg=max(rows,key=lambda s:s.get('updated_at',0))
        return {**capture_progress.snapshot(workspace,cfg),'retry_request':{'schedule_id':cfg['id'],'version':request_version(cfg)}}

    return r
