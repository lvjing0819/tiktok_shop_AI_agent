"""Owner-configured normalized supplier connector. No arbitrary URL fetching.

The connector is a deployment-owned service which implements the documented
normalized contract; this is not a claim of direct 1688 API compatibility.
"""
import json
import os
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from app import product_source
from app.tool_registry import ExecutionError

MAX_RESPONSE = 1024 * 1024


async def fetch(url):
    offer = product_source.offer_id(url)
    endpoint = os.getenv('SUPPLIER_1688_ENDPOINT', '').strip()
    token = os.getenv('SUPPLIER_1688_TOKEN', '').strip()
    if not endpoint or not token:
        return None
    target = urlsplit(endpoint)
    if target.scheme != 'https' or not target.hostname or target.username or target.password or target.fragment or target.query:
        raise ExecutionError('供应商连接地址必须为管理员配置的HTTPS接口')
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
            async with client.stream('POST', endpoint, json={'offer_id': offer},
                                     headers={'Authorization': 'Bearer '+token, 'Accept': 'application/json'}) as response:
                if response.status_code != 200:
                    raise ExecutionError('供应商连接失败，请检查授权及接口状态')
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE:
                        raise ExecutionError('供应商结果超出大小限制')
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('offer_id') != offer or data.get('complete') is not True:
            raise ExecutionError('供应商结果不完整或商品编号不一致')
        snapshot = data.get('snapshot')
        if not isinstance(snapshot, dict) or 'product_code' in snapshot:
            raise ExecutionError('供应商结果格式错误')
        body = product_source.SourceImport.model_validate(snapshot)
        if product_source.offer_id(body.url) != offer:
            raise ExecutionError('供应商结果链接与请求不一致')
        return body
    except (httpx.HTTPError, ValueError, ValidationError):
        raise ExecutionError('供应商连接或资料校验失败；不会猜测商品资料') from None
