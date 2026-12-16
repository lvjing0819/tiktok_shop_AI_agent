"""Workspace-owned seller grants; no credentials leave the trusted service."""
import hashlib
import json
from urllib.parse import parse_qs, urlsplit
import time
from contextlib import contextmanager
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from app import store, shop_api as api

MARKETS = {'MY':'马来西亚','MX':'墨西哥','US':'美国','GB':'英国','EU':'欧盟','KR':'韩国','JP':'日本','TH':'泰国','SA':'沙特','AU':'澳大利亚','CA':'加拿大','TR':'土耳其'}
EU_MEMBERS = {'AT','BE','BG','HR','CY','CZ','DK','EE','FI','FR','DE','GR','HU','IE','IT','LV','LT','LU','MT','NL','PL','PT','RO','SK','SI','ES','SE'}

class StartAuthorization(BaseModel):
    model_config = ConfigDict(extra='forbid')
    country: str = Field(pattern=r'^[A-Z]{2}$')
    application: str = Field(default='project', pattern=r'^(project|custom)$')
    note: str = Field(default='', max_length=200)
    app_key: str | None = Field(default=None, min_length=1, max_length=200)
    app_secret: SecretStr | None = None
    authorization_url: str | None = Field(default=None, max_length=2048)
    redirect_uri: str | None = Field(default=None, max_length=2048)

    @model_validator(mode='after')
    def valid(self):
        if self.country not in MARKETS:
            raise ValueError('未知国家或地区')
        custom = (self.app_key, self.app_secret, self.authorization_url, self.redirect_uri)
        if self.application == 'custom' and not all(custom):
            raise ValueError('其他应用需要 App Key、App Secret、官方授权链接和已登记的回调地址')
        if self.application == 'project' and any(custom):
            raise ValueError('复用项目应用时请勿提交其他应用凭据')
        if self.app_secret and not 1 <= len(self.app_secret.get_secret_value()) <= 4096:
            raise ValueError('App Secret 长度无效')
        return self


def metadata(workspace, connection_id):
    row = store.get(connection_id, 'shop_grant', workspace)
    if not row:
        raise api.ShopError('店铺连接不存在或不属于当前工作区')
    return row


def grant_config(workspace, connection_id):
    row = metadata(workspace, connection_id)
    if row['application'] == 'project':
        return api.config(oauth=True)
    try:
        cfg = json.loads(api.cipher().decrypt(row['sealed_config'].encode()))
    except Exception:
        raise api.ShopError('无法解密应用配置，请使用原加密密钥') from None
    return cfg


@contextmanager
def selected(workspace, connection_id):
    if connection_id == 'legacy':
        yield
    else:
        cfg = grant_config(workspace, connection_id)
        with api.using_connection(workspace, connection_id, cfg):
            yield


def start(workspace, body):
    # Bound pending credentials too; a callback cannot grow workspace state forever.
    grants = store.list_records('shop_grant', workspace)
    if len(grants) >= 100:
        raise api.ShopError('连接数量已达100，请先移除不再使用的连接')
    cfg = api.config(oauth=True) if body.application == 'project' else api.config(oauth=True, values={
        'SHOP_APP_KEY':body.app_key, 'SHOP_APP_SECRET':body.app_secret.get_secret_value(),
        'SHOP_AUTHORIZATION_URL':body.authorization_url, 'SHOP_OAUTH_REDIRECT_URI':body.redirect_uri,
    })
    identifier = str(uuid4())
    row = {'id':identifier, 'application':body.application, 'country':body.country,
           'note':body.note, 'created_at':time.time(), 'confirmed_at':None, 'sealed_config':None}
    if body.application == 'custom':
        row['sealed_config'] = api.cipher().encrypt(json.dumps(cfg).encode()).decode()
    with api.using_connection(workspace, identifier, cfg):
        # Existing legacy and other grants never change when starting a new grant.
        with store.db(write=True) as conn:
            store.put(conn, 'shop_grant', row, workspace)
        try:
            result = api.begin(workspace)
            state = parse_qs(urlsplit(result['authorization_url']).query)['state'][0]
            key = hashlib.sha256(state.encode()).hexdigest()
            with store.db(write=True) as conn:
                pending = store.get(key, 'shop_oauth_state', '_oauth', conn)
                pending['connection_id'] = identifier
                store.put(conn, 'shop_oauth_state', pending, '_oauth')
        except Exception:
            store.remove(identifier, 'shop_grant', workspace)
            raise
    return {**result, 'connection_id':identifier, 'status':'connecting'}


async def complete(pending, state, code, denied):
    workspace, identifier = pending['target_shop'], pending['connection_id']
    with selected(workspace, identifier):
        generation = api.connection(workspace)["generation"]
        result = await api._callback_single(state, code, denied)
        if result['status'] == 'connected':
            with store.db(write=True) as conn:
                item = api.locked(conn, workspace, generation, api.config())
                if item.get("status") != "connected":
                    raise api.ShopError("连接已变化，请重新授权")
                item['status'] = 'pending_confirmation'
                store.put(conn, 'shop_connection', item, workspace)
    return {**result, 'connection_id':identifier,
            'status':'pending_confirmation' if result['status']=='connected' else result['status']}


def confirm(workspace, identifier):
    row = metadata(workspace, identifier)
    with selected(workspace, identifier):
        cfg = api.config()
        with store.db(write=True) as conn:
            item = api.connection(workspace, conn)
            if not item or item.get('status') not in ('pending_confirmation','connected'):
                raise api.ShopError('请先完成卖家授权和店铺验证')
            item = api.locked(conn, workspace, item['generation'], cfg)
            shops = api.unseal(item['sealed'], cfg)['shops']
            expected = EU_MEMBERS if row['country']=='EU' else {row['country']}
            if not any(s.get('region') in expected for s in shops):
                raise api.ShopError('实际授权店铺与所选国家或地区不符，请使用对应卖家账号重新授权')
            item['status'] = 'connected'
            store.put(conn, 'shop_connection', item, workspace)
            if not row.get('confirmed_at'):
                store.put(conn, 'shop_sync_start', {'id':identifier, 'connection_id':identifier,
                    'status':'pending', 'created_at':time.time(), 'next_at':0}, workspace)
            row['confirmed_at'] = time.time()
            store.put(conn, 'shop_grant', row, workspace)
    return {'connection_id':identifier,'status':'connected','data_verified':True}


def remove(workspace, identifier):
    if identifier == 'legacy':
        return api.disconnect(workspace)
    with selected(workspace, identifier):
        api.disconnect(workspace)
    store.remove(identifier, 'shop_grant', workspace)
    return {'connection_id':identifier,'status':'disconnected','remote_revoked':False}


def cached(workspace, identifier):
    with selected(workspace, identifier):
        cfg = api.config()
        item = api.connection(workspace)
        rows = api.unseal(item['sealed'],cfg).get('shops',[]) if item and item.get('sealed') else []
    return item, rows


def listing(workspace):
    connections, countries = [], {}
    identifiers = [('legacy',None)] + [(r['id'],r) for r in store.list_records('shop_grant', workspace)]
    for identifier, meta in identifiers:
        try:
            item, rows = cached(workspace, identifier)
            if not item: continue
            status = item.get('status','disconnected')
            if meta and not meta.get('confirmed_at') and status=='connected':
                status='pending_confirmation'
            public = {'id':identifier, 'status':status, 'application':meta['application'] if meta else 'project',
                      'note':meta['note'] if meta else '', 'requested_country':meta['country'] if meta else None,
                      'last_verified_at':item.get('last_verified_at'), 'shops':[]}
            for row in rows:
                shop = {k:row.get(k) for k in ('id','name','region','seller_type','code')}
                shop.update(connection_id=identifier, status=status)
                public['shops'].append(shop)
                if status=='connected':
                    region = row.get('region') or 'UNKNOWN'
                    if region in EU_MEMBERS: region = 'EU'
                    countries.setdefault(region, {'country':region,'name':MARKETS.get(region,region),'shops':[]})['shops'].append(shop)
            connections.append(public)
        except api.ShopError as exc:
            connections.append({'id':identifier,'status':'needs_reauthorization','error':str(exc),'shops':[]})
    authorized = set(countries)
    return {'connections':connections,'countries':list(countries.values()),
            'markets':[{'country':k,'name':v,'authorized':k in authorized,
                        'availability':'requires_platform_verification'} for k,v in MARKETS.items()],
            'read_only':True}


async def discover(workspace):
    rows, errors, request_ids = {}, [], []
    first_error = None
    identifiers = ['legacy'] + [r['id'] for r in store.list_records('shop_grant',workspace) if r.get('confirmed_at')]
    for identifier in identifiers:
        try:
            with selected(workspace, identifier):
                item = api.connection(workspace)
                if not item or item.get('status') not in ('connected','authorized'):continue
                result = await api._shops_single(workspace)
            request_ids.append(result.get('request_id'))
            for row in result['shops']:
                rows.setdefault(row['id'],{**row,'connection_id':identifier})
        except api.ShopError as exc:
            if first_error is None: first_error = exc
            errors.append({'connection_id':identifier,'error':str(exc)})
    if not request_ids:
        if first_error is not None: raise first_error
        raise api.ShopError('没有可用的 Shop 授权，请先连接店铺',failure_code='AUTH_REQUIRED')
    return {'status':'connected','data_verified':True,'read_only':True,'shops':list(rows.values()),
            'complete':not errors,'connection_errors':errors,'request_id':request_ids[-1],'retrieved_at':time.time()}


def connection_for_shop(workspace, shop_id):
    identifiers = ['legacy'] + [r['id'] for r in store.list_records('shop_grant',workspace) if r.get('confirmed_at')]
    for identifier in identifiers:
        try:
            item, rows = cached(workspace, identifier)
            if item and item.get('status')=='connected' and any(r['id']==shop_id for r in rows):
                return identifier
        except api.ShopError:
            continue
    raise api.ShopError('店铺不在当前工作区已确认的授权列表')
