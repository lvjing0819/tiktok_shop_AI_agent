"""Validated, owner-supplied 1688 source snapshots; no network or stock mutation."""
import hashlib
import json
import re
import time
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, field_validator, model_validator
from sqlalchemy import select
from app import business as b, store


def offer_id(url):
    try:
        u = urlsplit(url)
        match = re.fullmatch(r'/offer/([0-9]{1,32})\.html', u.path)
        if u.scheme == 'https' and u.netloc == 'detail.1688.com' and match:
            return match.group(1)
    except ValueError:
        pass
    raise ValueError('需要有效的1688商品详情HTTPS链接')


def key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


class SourceSKU(b.Input):
    external_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    procurement_cny: Decimal = Field(ge=0, le=100000000, max_digits=12, decimal_places=4)


class SourceImport(b.Input):
    url: str = Field(max_length=2048)
    product_code: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,64}$')
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default='', max_length=8000)
    main_images: list[str] = Field(min_length=1, max_length=30)
    detail_images: list[str] = Field(default_factory=list, max_length=100)
    skus: list[SourceSKU] = Field(min_length=1, max_length=200)

    @field_validator('url')
    @classmethod
    def source_url(cls, value):
        return 'https://detail.1688.com/offer/' + offer_id(value) + '.html'

    @field_validator('main_images', 'detail_images')
    @classmethod
    def image_urls(cls, values):
        for value in values:
            u = urlsplit(value)
            if len(value) > 2048 or u.scheme != 'https' or not u.hostname or u.username or u.password:
                raise ValueError('图片必须为HTTPS引用')
        return list(dict.fromkeys(values))

    @model_validator(mode='after')
    def unique_skus(self):
        if len({s.external_id for s in self.skus}) != len(self.skus):
            raise ValueError('供应商SKU编号重复')
        return self


def import_source(workspace, body: SourceImport):
    """Atomic first import; exact replay returns existing record; changes require future revision flow."""
    external_id = offer_id(body.url)
    source_id = key(workspace, '1688', external_id)
    payload = body.model_dump(mode='json')
    digest = key(payload)
    with store.db(write=True) as conn:
        old = store.get(source_id, 'product_source', workspace, conn)
        if old:
            if old['fingerprint'] != digest:
                raise b.BusinessError('商品已导入；修改需要独立版本确认')
            return old
        code = body.product_code or 'PRD-' + source_id[:16]
        code_id = key(workspace, 'product_code', code)
        if store.get(code_id, 'product_code', workspace, conn):
            raise b.BusinessError('内部商品编号已存在')
        product_id = str(uuid4())
        now = time.time()
        conn.execute(b.goods.insert().values(id=product_id, workspace=workspace, name=body.title,
            facts=body.description, revision=1, created_at=now))
        sku_map = []
        for index, sku in enumerate(body.skus, 1):
            sku_id = str(uuid4())
            sku_code = f'{code}-{index:03d}'
            if conn.execute(select(b.skus.c.id).where(b.skus.c.workspace == workspace, b.skus.c.code == sku_code)).first():
                raise b.BusinessError('内部SKU编号已存在')
            conn.execute(b.skus.insert().values(id=sku_id, workspace=workspace, product_id=product_id,
                code=sku_code, name=sku.name, created_at=now))
            sku_map.append({'external_id': sku.external_id, 'sku_id': sku_id, 'code': sku_code})
        store.put(conn, 'product_code', {'id': code_id, 'product_id': product_id, 'code': code}, workspace)
        result = {'id': source_id, 'product_id': product_id, 'product_code': code,
            'external_id': external_id, 'revision': 1, 'fingerprint': digest,
            'source': 'owner_supplied', 'data_verified': False, 'media_downloaded': False,
            'created_at': now, 'snapshot': payload, 'sku_map': sku_map}
        store.put(conn, 'product_source', result, workspace)
        return result
