"""Fixed official Affiliate endpoints, using existing workspace-scoped grants.

This trusted business adapter is separate from the existing read-only sandbox
gateway. Neither models nor job payloads can supply a URL or credentials.
"""
import json
import re
import time
from email.utils import parsedate_to_datetime
import httpx
from app import shop_api as api, shop_connections as connections, execution_context, store
from app.tool_registry import ExecutionError

SEARCH = '/affiliate_seller/202608/marketplace_creators/search'
QUOTA = '/affiliate_seller/202607/creator_outreach/quota'
ELIGIBILITY = '/affiliate_seller/202610/creator_outreach/eligibility/check'
COLLABORATIONS = '/affiliate_seller/202508/target_collaborations'
PRODUCTS = '/product/202309/products'
SCOPES = {'seller.creator_marketplace.read','seller.affiliate_collaboration.read','seller.affiliate_collaboration.write'}
READS = {('GET','/authorization/202309/shops'),('GET','/product/202309/categories'),('POST',PRODUCTS+'/search'),('POST',SEARCH),('GET',QUOTA),('POST',ELIGIBILITY),('POST',COLLABORATIONS+'/search')}


def retry_seconds(value):
    if not value:return None
    try:return max(0,float(value))
    except (ValueError,TypeError):
        try:return max(0,parsedate_to_datetime(value).timestamp()-time.time())
        except (ValueError,TypeError,OverflowError):return None


def allowed(method,path,write):
    if (method,path) in READS:return not write
    if method=='GET' and re.fullmatch(r'/product/202309/products/[0-9]{1,40}',path):return not write
    if method=='GET' and re.fullmatch(r'/affiliate_seller/202508/target_collaborations/[0-9]{1,40}',path):return not write
    return bool(write and ((method=='POST' and path==COLLABORATIONS) or
        (method=='PUT' and re.fullmatch(r'/affiliate_seller/202508/target_collaborations/[0-9]{1,40}',path))))


class OfficialClient:
    def __init__(self,workspace,shop_id,connection_id=None):
        self.workspace,self.shop_id,self.connection_id=workspace,shop_id,connection_id
        self.http=None

    async def __aenter__(self):
        identifiers=[self.connection_id] if self.connection_id else ['legacy']+[r['id'] for r in store.list_records('shop_grant',self.workspace) if r.get('confirmed_at')]
        matches=[]
        for identifier in identifiers:
            try:
                with connections.selected(self.workspace,identifier):
                    cfg=api.config();item=api.connection(self.workspace)
                    if not item or item.get('status')!='connected':continue
                    data=api.unseal(item['sealed'],cfg)
                    shops=[s for s in data.get('shops',[]) if s.get('id')==self.shop_id]
                    if len(shops)==1 and SCOPES<=set(data['tokens'].get('granted_scopes',[])):
                        matches.append((identifier,cfg,shops[0]))
            except api.ShopError:continue
        if len(matches)!=1:raise ExecutionError('未唯一匹配包含达人查询和合作读写权限的店铺授权；请在连接设置中确认，勿在聊天发送密钥')
        self.connection_id,self.cfg,self.shop=matches[0]
        with connections.selected(self.workspace,self.connection_id):
            self.tokens,_=await api.access(self.workspace,self.cfg)
        self.http=httpx.AsyncClient(timeout=40,follow_redirects=False)
        return self

    async def __aexit__(self,*_):
        if self.http:await self.http.aclose()

    def clean(self,value):
        private=[self.cfg['app_secret'],self.tokens.get('access_token'),self.tokens.get('refresh_token'),self.shop.get('cipher')]
        def walk(v):
            if isinstance(v,dict):return {k:walk(x) for k,x in v.items() if str(k).lower() not in {'cipher','shop_cipher','app_secret','access_token','refresh_token','sign','authorization'}}
            if isinstance(v,list):return [walk(x) for x in v]
            if isinstance(v,str):
                for secret in private:
                    if secret and len(secret)>=8:v=v.replace(secret,'[redacted]')
            return v
        return walk(value)

    async def call(self,path,method='GET',query=None,body=None,write=False,write_deadline=None):
        if not allowed(method,path,write):raise ExecutionError('达人适配器拒绝未登记的接口或写入类型')
        execution_context.remote_call(path)
        if self.tokens.get('access_token_expire_in',0)<=time.time()+120:
            with connections.selected(self.workspace,self.connection_id):
                self.tokens,_=await api.access(self.workspace,self.cfg)
        params={'app_key':self.cfg['app_key'],'timestamp':str(int(time.time())),**(query or {})}
        if not path.startswith('/authorization/'):params['shop_cipher']=self.shop['cipher']
        raw=b'' if body is None else json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
        params['sign']=api.sign(path,params,raw,self.cfg['app_secret'])
        if write and write_deadline is not None and time.time()>=write_deadline:
            return {'kind':'not_sent','reason':'deadline_reached','write_started':False}
        try:
            response=await self.http.request(method,api.API_ROOT+path,params=params,content=raw or None,headers={'x-tts-access-token':self.tokens['access_token'],'content-type':'application/json'})
            if len(response.content)>2_000_000:return {'kind':'schema_error','http_status':response.status_code,'reason':'output_limit'}
            try:value=response.json()
            except ValueError:value={}
            valid=isinstance(value,dict) and type(value.get('code'))is int
            kind='http_error' if response.status_code!=200 else 'schema_error' if not valid else 'business_error' if value['code']!=0 else 'success'
            if kind=='success' and not isinstance(value.get('data'),dict):kind='schema_error'
            return self.clean({**(value if isinstance(value,dict) else {}),'kind':kind,'http_status':response.status_code,'retry_after_seconds':retry_seconds(response.headers.get('Retry-After'))})
        except httpx.RequestError as error:
            causes=[];cause=error
            for _ in range(8):
                if cause is None:break
                causes.append({'type':type(cause).__name__,'errno':getattr(cause,'errno',None)})
                cause=cause.__cause__ or cause.__context__
            return {'kind':'network_error','error_type':type(error).__name__,'causes':causes,'write_outcome_unknown':write}
