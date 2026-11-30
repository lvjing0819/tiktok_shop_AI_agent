"""Read/verify append-only history. No update or deletion endpoint exists."""
from fastapi import APIRouter,Depends,Query
from pydantic import Field
from typing import Literal
from app import audit_ledger as ledger,harness,store


class Checkpoint(harness.Strict):
    protocol: Literal[1]
    database_id: str = Field(pattern=r'^[0-9a-f]{64}$')
    workspace: str = Field(min_length=1,max_length=100)
    seq: int = Field(ge=0,strict=True)
    tip: str = Field(pattern=r'^[0-9a-f]{64}$')
    key_id: str = Field(pattern=r'^[0-9a-f]{16}$')
    signature: str = Field(pattern=r'^[0-9a-f]{64}$')


class Verify(harness.Strict):
    expected_checkpoint: Checkpoint | None = None


def router(scope):
    r=APIRouter(tags=['Immutable audit history'])
    @r.get('/api/audit/events')
    def events(after:int=Query(default=0,ge=0),limit:int=Query(default=100,ge=1,le=200),run_id:str|None=Query(default=None,max_length=100),workspace=Depends(scope)):
        rows=ledger.history(workspace,after,limit,run_id)
        return {'events':rows,'next_after':rows[-1]['seq'] if rows else after,'workspace_chain':True}
    @r.post('/api/audit/verify')
    def verify(body:Verify,workspace=Depends(scope)):
        return ledger.record_verification(workspace,ledger.verify(workspace,body.expected_checkpoint.model_dump() if body.expected_checkpoint else None))
    @r.get('/api/audit/checkpoint')
    def checkpoint(workspace=Depends(scope)):
        result=ledger.verify(workspace)
        if not result['valid']:raise ledger.AuditError(result['code'])
        return {'checkpoint':result.get('checkpoint'),'fully_checkpointed':result['fully_checkpointed'],'verified_seq':result['seq']}
    @r.get('/api/audit/status')
    def status(workspace=Depends(scope)):
        return {'last_verification':store.get(workspace,ledger.ALERT_KIND,workspace),'append_only':True,'authenticated_chain':True,'host_admin_resistant':False,'verification_interval_seconds':ledger.monitor_interval()}
    return r
