"""Read-only MX seller API. Store catalog data separately from shop business tables."""
import asyncio
import hashlib
import tempfile
from html.parser import HTMLParser
import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse
import json
import re
import time
from urllib.parse import urlsplit
from . import creblock_analysis, creblock as cb, shop_api as api, shop_connections as auth, shop_read

WORKSPACE = 'default'
MEDIA = cb.DRIVE/'10_Products'
PROMOTIONS = '/promotion/202309/activities/search'


def shops():
    return {str(s['id']):s for g in auth.listing(WORKSPACE)['countries']
            if g['country']=='MX' for s in g['shops'] if s['region']=='MX'}


async def request(shop, path, query=None, payload=None):
    if not (path==PROMOTIONS or re.fullmatch(r'/(?:product/202309/products|promotion/202309/activities)/[0-9]{1,30}',path)):
        raise ValueError('未开放的商品接口')
    body=json.dumps(payload,separators=(',',':')).encode() if path==PROMOTIONS else b''
    with auth.selected(WORKSPACE,auth.connection_for_shop(WORKSPACE,shop['id'])):
        cfg=api.config()
        for attempt in range(2):
            tokens,gen=await api.access(WORKSPACE,cfg,force=bool(attempt))
            current=api.connection(WORKSPACE)
            if not current or current['generation']!=gen or not current.get('sealed'):
                raise api.ShopError('请重新检查店铺连接')
            shop_row=next((s for s in api.unseal(current['sealed'],cfg).get('shops',[])
                           if s['id']==shop['id'] and s.get('region')=='MX'),None)
            if not shop_row:
                raise api.ShopError('未授权的墨西哥店铺')
            params={'app_key':cfg['app_key'],'timestamp':str(int(time.time())),
                    'shop_cipher':shop_row['cipher'],**(query or {})}
            params['sign']=api.sign(path,params,body,cfg['app_secret'])
            try:
                value=await api.request_json(api.API_ROOT+path,method='POST' if body else 'GET',
                    params=params,content=body or None,headers={'x-tts-access-token':tokens['access_token'],
                    'Content-Type':'application/json'})
            except api.ShopAPIError as exc:
                if exc.code==105002 and not attempt:
                    continue
                raise
            with api.store.db() as conn:
                api.locked(conn,WORKSPACE,gen,cfg)
            return value['data']


async def gather_shop(shop):
    async def pages(promos):
        token=''
        rows={}
        seen=set()
        for _ in range(100):
            if promos:
                data=await request(shop,PROMOTIONS,payload={'status':'ONGOING','page_size':50,'page_token':token})
            else:
                data=(await shop_read.post(WORKSPACE,shop,'products',{'status':'ALL'},
                        {'page_size':'50',**({'page_token':token} if token else {})}))['data']
            for item in shop_read.list_field(data,'activities' if promos else 'products'):
                rows[item['id']]=item
            token=data.get('next_page_token')
            if not token:
                if data.get('total_count',len(rows))!=len(rows):
                    raise api.ShopError('分页数量变化，请重新同步')
                return list(rows.values())
            if token in seen:
                break
            seen.add(token)
        raise api.ShopError('商品或活动分页不完整')

    sem=asyncio.Semaphore(3)
    async def detail(item,promo=False):
        path='/promotion/202309/activities/' if promo else '/product/202309/products/'
        async with sem:
            for attempt in range(2):
                try:
                    data=await request(shop,path+item['id'])
                    if data.get('activity_id' if promo else 'id')!=item['id']:
                        raise api.ShopError('详情 ID 不符')
                    return {**item,**data}
                except api.ShopError:
                    if not attempt:
                        await asyncio.sleep(1)
                    elif not promo and item['status']=='DRAFT':
                        return {**item,'partial':True}
                    else:
                        raise
    products=await pages(False)
    details=await asyncio.gather(*(detail(p) for p in products))
    try:
        promos=await pages(True)
        offers=await asyncio.gather(*(detail(p,True) for p in promos if p['activity_type'] in
                                     ('FIXED_PRICE','FLASHSALE','DIRECT_DISCOUNT')))
    except api.ShopError as exc:
        return details,[],str(exc)
    return details,offers,''




class Description(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.images=[]
        self.lines=[]
        self.feed(html or '')
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag=='img' and dict(attrs).get('src'):
            self.images.append(dict(attrs)['src'])
        if tag in ('br','div','p','li'):
            self.lines.append('\n')

    def handle_data(self, data):
        self.lines.append(data)

    @property
    def text(self):
        return '\n'.join(x.strip() for x in ''.join(self.lines).splitlines() if x.strip())


def picture(value):
    return next(iter((value or {}).get('urls') or (value or {}).get('thumb_urls') or []),'')


def images(p):
    main=[picture(i) for i in p.get('main_images',[])]
    details=Description(p.get('description')).images
    sku=[picture(a.get('sku_img')) for s in p.get('skus',[]) for a in s.get('sales_attributes',[])]
    size=picture((p.get('size_chart') or {}).get('image'))
    return main,details,sku,[size] if size else []


def image_key(url):
    u=urlsplit(url)
    if u.scheme!='https' or not (u.hostname or '').endswith(('.ibyteimg.com','.tiktokcdn.com','.byteimg.com','.tiktokcdn-us.com')) or u.username or u.port:
        return None
    return hashlib.sha256((u.hostname+u.path).encode()).hexdigest()


async def cache_images(products):
    MEDIA.mkdir(exist_ok=True)
    urls={image_key(u):u for p in products for group in images(p) for u in group if u}
    sem=asyncio.Semaphore(6)
    async with httpx.AsyncClient(timeout=25,follow_redirects=False) as client:
        async def fetch(key,url):
            if not key:
                return False
            target=MEDIA/key
            if target.is_file() and not target.is_symlink():
                return True
            async with sem:
                for _ in range(2):
                    try:
                        async with client.stream('GET',url) as response:
                            response.raise_for_status()
                            data=bytearray()
                            async for part in response.aiter_bytes():
                                data.extend(part)
                                if len(data)>16000000:
                                    return False
                        if not mime(data):
                            return False
                        with tempfile.NamedTemporaryFile(dir=MEDIA,delete=False) as f:
                            f.write(data)
                        Path(f.name).replace(target)
                        return True
                    except httpx.HTTPError:
                        await asyncio.sleep(.4)
            return False
        done=await asyncio.gather(*(fetch(k,v) for k,v in urls.items()))
    return len(done),done.count(False)


def mime(data):
    if data[:3]==b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:8]==b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:4]==b'RIFF' and data[8:12]==b'WEBP':
        return 'image/webp'


def promotions(activities):
    offers={}
    for a in activities:
        if a['status']!='ONGOING':
            continue
        for product in a.get('products',[]):
            if a['product_level']=='VARIATION':
                variants=product.get('skus',[])
            elif a['product_level']=='PRODUCT':
                variants=[product]
            else:
                continue
            for variant in variants:
                sku=variant['id'] if a['product_level']=='VARIATION' else None
                price=variant.get('activity_price') or {}
                offers.setdefault((product['id'],sku),[]).append({
                    'id':a['id'],'type':a['activity_type'],'name':a.get('title',''),
                    'level':a['product_level'],'start':int(a.get('begin_time') or 0),
                    'end':int(a.get('end_time') or 0),'amount':price.get('amount'),
                    'currency':price.get('currency')})
    return offers


def profile(p,offers):
    main,detail,_,size=images(p)
    skus=[]
    for v in p.get('skus',[]):
        price=v.get('price') or {}
        attrs=v.get('sales_attributes',[])
        image=next((picture(a['sku_img']) for a in attrs if a.get('sku_img')),None)
        inventory=[x['quantity'] for x in v.get('inventory',[]) if isinstance(x.get('quantity'),int)]
        skus.append(dict(id=v['id'],seller=v.get('seller_sku',''),
            specs=[{'name':a.get('name'),'value':a.get('value_name')} for a in attrs],
            image=image_key(image) if image else None,
            stock=sum(inventory) if inventory else None,original=price.get('sale_price'),
            currency=price.get('currency'),offers=offers.get((p['id'],None),[])+offers.get((p['id'],v['id']),[])))
    def keys(urls):
        return list(dict.fromkeys(image_key(u) for u in urls if u))
    return dict(id=p['id'],title=p.get('title',''),status=p['status'],partial=p.get('partial',False),
                brand=(p.get('brand') or {}).get('name'),category=[v.get('local_name') or v.get('name') for v in p.get('category_chains',[])],
                description=Description(p.get('description')).text,main=keys(main),detail=keys(detail),
                sizes=keys(size),skus=skus,updated=p.get('update_time'),weight=p.get('package_weight'),
                dimensions=p.get('package_dimensions'),attributes=[
                    dict(name=x.get('name'),values=[v.get('name') for v in x.get('values',[])])
                    for x in p.get('product_attributes',[])])


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS cb_mx_products(
        shop TEXT, product TEXT, data TEXT NOT NULL, synced INTEGER NOT NULL,
        PRIMARY KEY(shop,product))""")
    db.execute("""CREATE TABLE IF NOT EXISTS cb_mx_sync(
        shop TEXT PRIMARY KEY, synced INTEGER NOT NULL, summary TEXT NOT NULL)""")


def save(shop,products,activities,error,synced,pictures):
    offers=promotions(activities)
    rows=[profile(p,offers) for p in products]
    if not rows or len({p['id'] for p in rows})!=len(rows):
        raise ValueError('空结果或重复商品 ID，保留旧档案')
    if shop not in shops():
        raise api.ShopError('墨西哥店铺授权已变更')
    summary=dict(synced=synced,activities=len(activities),promotion_error=error,
                 pictures=pictures[0],missing=pictures[1],products=len(rows),
                 skus=sum(len(p['skus']) for p in rows))
    with cb.connection() as db:
        schema(db)
        db.execute('BEGIN IMMEDIATE')
        prior=db.execute('SELECT synced FROM cb_mx_sync WHERE shop=?',(shop,)).fetchone()
        if prior and prior[0]>=synced:
            raise ValueError('已有较新版本')
        for row in rows:
            creblock_analysis.attach(db,shop,row)
        db.executemany('INSERT OR REPLACE INTO cb_mx_products VALUES(?,?,?,?)',
                       [(shop,p['id'],json.dumps(p,ensure_ascii=False),synced) for p in rows])
        db.execute('INSERT OR REPLACE INTO cb_mx_sync VALUES(?,?,?)',(shop,synced,json.dumps(summary)))
    return summary


def read(shop):
    with cb.connection() as db:
        schema(db)
        result=db.execute('SELECT summary FROM cb_mx_sync WHERE shop=?',(shop,)).fetchone()
        rows=[json.loads(r[0]) for r in db.execute(
            'SELECT data FROM cb_mx_products JOIN cb_mx_sync USING(shop,synced) WHERE shop=? ORDER BY product DESC',(shop,))]
        for row in rows:
            if not row.get("analysis"):
                creblock_analysis.attach(db,shop,row)
    return dict(summary=json.loads(result[0]) if result else None,products=rows)


def photo_ids(rows):
    keys=set()
    for p in rows:
        keys.update(p['main']+p['detail']+p['sizes'])
        keys.update(s['image'] for s in p['skus'] if s['image'])
    return keys


def authorized(shop_id):
    shop=shops().get(shop_id)
    if not shop:
        raise HTTPException(403,'请检查墨西哥店铺授权')
    return shop


sync_lock=asyncio.Lock()


async def sync(shop):
    if sync_lock.locked():
        raise HTTPException(409,'商品档案同步中，请稍后刷新')
    async with sync_lock:
        await asyncio.to_thread(cb.snapshot)
        products,activities,error=await gather_shop(shop)
        stamp=int(time.time())
        pictures=await cache_images(products)
        result=await asyncio.to_thread(save,shop['id'],products,activities,error,stamp,pictures)
        try:
            await asyncio.to_thread(cb.snapshot)
        except (OSError,HTTPException,ValueError):
            raise HTTPException(503,'档案已保存，备份失败，请重新连接 Elements 后备份') from None
        return result


def with_image_text(catalog):
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / '.creblock-local' / 'images.json'
    try:
        index = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return catalog
    if not isinstance(index, dict):
        return catalog
    for product in catalog['products']:
        product['imageText'] = {
            key: {field: index[key][field] for field in ('text', 'labels', 'note', 'state')}
            for key in photo_ids([product]) if key in index
        }
    return catalog


def routes(router):
    @router.get('/mx/shops')
    def list_mx():
        return [{'id':k,'name':v.get('name')} for k,v in shops().items()]

    @router.get('/mx/{shop_id}/products')
    def products(shop_id:str):
        authorized(shop_id)
        return with_image_text(read(shop_id))

    @router.post('/mx/{shop_id}/sync')
    async def refresh(shop_id:str):
        try:
            return await sync(authorized(shop_id))
        except api.ShopError as exc:
            raise HTTPException(502,str(exc)) from None
        except (ValueError,KeyError,TypeError,OSError):
            raise HTTPException(502,'请核查平台响应和移动硬盘连接后重试') from None

    @router.get('/mx/{shop_id}/images/{key}')
    def image(shop_id:str,key:str):
        authorized(shop_id)
        if not re.fullmatch('[0-9a-f]{64}',key) or key not in photo_ids(read(shop_id)['products']):
            raise HTTPException(404)
        path=MEDIA/key
        if not path.is_file() or path.resolve()!=path:
            raise HTTPException(404,'请连接 Elements 或重新同步')
        with path.open('rb') as f:
            kind=mime(f.read(12))
        if not kind:
            raise HTTPException(404)
        return FileResponse(path,media_type=kind,headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
