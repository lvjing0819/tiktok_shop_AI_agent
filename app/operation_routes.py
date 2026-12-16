from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
import asyncio
from pydantic import Field
from typing import Annotated
from uuid import UUID
from fastapi.responses import Response
from app import task_files,code_authorization
from app import harness, leader, store, model, agent_artifacts
from app.tool_registry import ExecutionError


class PlanRequest(harness.Strict):
    question: str = Field(min_length=1,max_length=4000)
    budget: harness.Budget = Field(default_factory=harness.Budget)
    file_ids: list[Annotated[str,Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')]] = Field(default_factory=list,max_length=8)


class Upload(harness.Strict):
    name: str = Field(min_length=1,max_length=105)
    content_b64: str = Field(max_length=1398112)
    allow_model: bool = Field(default=False,strict=True)


class Revision(harness.Strict):
    revision: int = Field(ge=1)
    state_version: int = Field(ge=1)


class Revise(Revision):
    plan: harness.Plan


class Approval(Revision):
    approved: bool


class CodeAuthorization(Revision):
    approved: bool = Field(strict=True)


def router(scope):
    r=APIRouter(tags=['Leader and business harness'])
    @r.post('/api/task-files',status_code=201)
    async def upload(request:Request,workspace=Depends(scope)):
        # Enforce the wire limit while streaming, before JSON/Pydantic allocate
        # an arbitrary body. Content-Length is not trusted or required.
        raw=bytearray()
        async for chunk in request.stream():
            if len(raw)+len(chunk)>1_500_000:raise HTTPException(413,'上传请求超出大小限制')
            raw.extend(chunk)
        try:body=Upload.model_validate_json(raw)
        except ValueError:raise HTTPException(422,'文件上传字段或编码无效') from None
        try:return await asyncio.to_thread(task_files.save,workspace,body.name,task_files.decode(body.content_b64),body.allow_model)
        except ExecutionError as e:raise HTTPException(422,str(e))
    @r.get('/api/task-files/{key}/download')
    def download(key:UUID,workspace=Depends(scope)):
        try:item,raw=task_files.read(workspace,str(key))
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
        from urllib.parse import quote
        with store.db(write=True) as conn:task_files.event(conn,workspace,item,'downloaded')
        return Response(raw,media_type='application/octet-stream',headers={'Content-Disposition':"attachment; filename*=UTF-8''"+quote(item['name']), 'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'"})
    @r.delete('/api/task-files/{key}')
    def delete_file(key:UUID,workspace=Depends(scope)):
        try:return task_files.delete(workspace,str(key))
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.get('/api/operations/{key}/files')
    def files(key:str,workspace=Depends(scope)):
        try:harness.get(key,workspace)
        except LookupError as e:raise HTTPException(404,str(e))
        return [task_files.metadata(i) for i in store.list_records(task_files.KIND,workspace) if i['run_id']==key and i['state']=='available']
    @r.get('/api/operations/tools')
    def tools(workspace=Depends(scope)):
        return {'tools':harness.registry().public(),'registry_version':'1','hot_reload':False}
    @r.get('/api/operations/metrics')
    def metrics(workspace=Depends(scope)):
        return harness.metrics(workspace)
    @r.get('/api/operations')
    def runs(workspace=Depends(scope)):
        rows=store.list_records('operation_run',workspace)
        return [{**{k:v for k,v in item.items() if k not in ('steps','events','lease_owner')}, 'progress':{'completed':sum(s['status']=='completed' for s in item['steps'].values()), 'total':len(item['plan']['steps'])}} for item in sorted(rows,key=lambda x:x['created_at'],reverse=True)[:100]]
    @r.post('/api/operations/plan',status_code=201)
    async def create(body:PlanRequest,workspace=Depends(scope)):
        try:return await leader.plan(workspace,body.question,body.budget,file_ids=body.file_ids)
        except LookupError as e:raise HTTPException(404,str(e))
        except (ExecutionError,model.ModelError) as e:raise HTTPException(502,str(e))
    @r.get('/api/operations/{key}')
    def detail(key:str,workspace=Depends(scope)):
        try:return {k:v for k,v in harness.get(key,workspace).items() if k!='lease_owner'}
        except LookupError as e:raise HTTPException(404,str(e))
    @r.get('/api/operations/{key}/traces')
    def traces(key:str,workspace=Depends(scope)):
        try:harness.get(key,workspace)
        except LookupError as e:raise HTTPException(404,str(e))
        return sorted([t for t in store.list_records('tool_trace',workspace) if t['run_id']==key],key=lambda x:x['started_at'])
    @r.post('/api/operations/{key}/start',status_code=202)
    def start(key:str,body:Revision,workspace=Depends(scope)):
        try:return harness.start(workspace,key,body.revision,body.state_version)
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.post('/api/operations/{key}/completion-review',status_code=202)
    def completion_review(key:str,body:Revision,background:BackgroundTasks,workspace=Depends(scope)):
        from app import manual_reviews
        try:
            run,job_id=manual_reviews.enqueue(workspace,key,body.revision,body.state_version)
            background.add_task(manual_reviews.process,workspace,job_id)
            return {k:v for k,v in run.items() if k!='lease_owner'}
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.put('/api/operations/{key}/plan')
    def revise(key:str,body:Revise,workspace=Depends(scope)):
        try:return harness.revise(workspace,key,body.revision,body.plan,body.state_version)
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.post('/api/operations/{key}/approval',status_code=202)
    def approve(key:str,body:Approval,workspace=Depends(scope)):
        try:return harness.approve(workspace,key,body.revision,body.approved,body.state_version)
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.post('/api/operations/{key}/code-authorization')
    def code_grant(key:str,body:CodeAuthorization,workspace=Depends(scope)):
        try:return code_authorization.set_grant(workspace,key,body.revision,body.state_version,body.approved)
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.post('/api/operations/{key}/resume',status_code=202)
    def resume(key:str,body:Revision,workspace=Depends(scope)):
        try:return harness.resume(workspace,key,body.revision,body.state_version)
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.post('/api/operations/{key}/cancel')
    def cancel(key:str,body:Revision,workspace=Depends(scope)):
        try:return harness.cancel(workspace,key,body.revision,body.state_version)
        except LookupError as e:raise HTTPException(404,str(e))
        except ExecutionError as e:raise HTTPException(409,str(e))
    @r.get('/api/operations/{key}/steps/{step_id}/result')
    def result(key:str,step_id:str,workspace=Depends(scope)):
        try:run=harness.get(key,workspace)
        except LookupError as e:raise HTTPException(404,str(e))
        result=run['steps'].get(step_id,{}).get('result')
        if not result:raise HTTPException(404,'该步骤尚无交付物')
        try:return agent_artifacts.load(result,workspace)
        except ExecutionError as e:raise HTTPException(410,str(e))
    @r.get('/api/operations/{key}/events')
    def events(key:str,workspace=Depends(scope)):
        try:harness.get(key,workspace)
        except LookupError as e:raise HTTPException(404,str(e))
        return sorted([e for e in store.list_records('agent_event',workspace) if e['run_id']==key],key=lambda e:e['at'])[-200:]
    return r
