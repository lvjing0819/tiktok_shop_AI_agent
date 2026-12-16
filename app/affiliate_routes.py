from fastapi import APIRouter,Depends,HTTPException
from fastapi.responses import Response
from app import store,affiliate_campaigns as campaigns
from app.tool_registry import ExecutionError


def router(scope):
    routes=APIRouter(tags=['Affiliate campaigns'])
    @routes.get('/api/affiliate/campaigns/{key}')
    def status(key:str,workspace=Depends(scope)):
        try:return campaigns.status_data(workspace,key)
        except ExecutionError as error:raise HTTPException(404,str(error)) from None
    @routes.get('/api/affiliate/campaigns/{key}/creators.csv')
    def csv_download(key:str,workspace=Depends(scope)):
        try:raw=campaigns.csv_data(workspace,key)
        except ExecutionError as error:raise HTTPException(404,str(error)) from None
        return Response(raw,media_type='text/csv',headers={'Content-Disposition':'attachment; filename="invited-creators.csv"','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    @routes.post('/api/affiliate/campaigns/{key}/cancel')
    def cancel(key:str,workspace=Depends(scope)):
        with store.db(write=True) as conn:
            row=store.get(key,campaigns.JOB,workspace,conn)
            if not row:raise HTTPException(404,'邀请任务不存在')
            row.update(cancel_requested=True,next_at=0)
            value=campaigns.unseal_record(campaigns.JOB,workspace,key,row['sealed'])
            if not value.get('operation'):
                value['status']='cancelled';row['status']='cancelled';row['sealed']=campaigns.seal_record(campaigns.JOB,workspace,key,value)
            store.put(conn,campaigns.JOB,row,workspace)
        return {'campaign_id':key,'cancel_requested':True,'summary':'停止后续邀请；已提交请求仍需核实，不会从平台撤回已发送邀请。'}
    return routes
