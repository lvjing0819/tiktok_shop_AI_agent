import pytest
from app import business as b, store
from app.product_source import SourceImport, import_source, offer_id


def sample(**overrides):
    return SourceImport.model_validate({
        'url': 'https://detail.1688.com/offer/123456.html?tracking=1',
        'title': 'Sample product',
        'main_images': ['https://example.com/main.jpg'],
        'skus': [{'external_id': '123', 'name': 'Red', 'procurement_cny': '12.50'}],
        **overrides,
    })


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'shop.sqlite'))
    monkeypatch.setenv('AUDIT_INTEGRITY_DIR', str(tmp_path / 'audit'))
    yield
    store.engine_for.cache_clear()


@pytest.mark.parametrize('url', [
    'http://detail.1688.com/offer/123.html',
    'https://detail.1688.com.evil.example/offer/123.html',
    'https://detail.1688.com@evil.example/offer/123.html',
    'https://detail.1688.com/other/123.html',
])
def test_invalid_offer(url):
    with pytest.raises(ValueError):
        offer_id(url)


def test_import_replay_and_isolation(isolated):
    body = sample(product_code='CS001')
    first = import_source('a', body)
    assert import_source('a', body) == first
    second = import_source('b', body)
    assert first['product_id'] != second['product_id']
    assert len(b.list_rows(b.goods, 'a')) == 1
    assert len(b.list_rows(b.skus, 'a')) == 1
    assert not b.list_rows(b.stock, 'a')
    assert first['media_downloaded'] is False
    assert first['data_verified'] is False
    with pytest.raises(b.BusinessError):
        import_source('a', sample(product_code='CS001', title='Changed'))


def test_sku_collision_rolls_back(isolated):
    product = b.create_goods('a', b.GoodsInput(name='Existing'))
    b.create_sku('a', b.SKUInput(product_id=product['id'], code='CS001-001'))
    with pytest.raises(b.BusinessError):
        import_source('a', sample(product_code='CS001'))
    assert len(b.list_rows(b.goods, 'a')) == 1
    assert not store.list_records('product_source', 'a')


def test_duplicate_sku_rejected():
    sku = {'external_id': 'same', 'name': 'Red', 'procurement_cny': '1.00'}
    with pytest.raises(ValueError):
        sample(skus=[sku, sku])


def test_research_lookup_and_handoff(isolated):
    import asyncio
    from app.operation_tools import build_registry, validate_delivery
    from app.tool_registry import ExecutionError
    registry = build_registry()
    tool = registry.get('research.1688.lookup', 'research')
    with pytest.raises(ExecutionError):
        registry.get('research.1688.lookup', 'content')
    args = {'url': sample().url}
    missing = asyncio.run(tool.handler({'workspace': 'a'}, args))
    assert missing['status'] == 'waiting_input'
    item = import_source('a', sample())
    result = asyncio.run(tool.handler({'workspace': 'a'}, args))
    assert result['status'] == 'completed'
    assert result['data']['product_id'] == item['product_id']
    assert result['data_verified'] is False
    validate_delivery(tool.name, result['data'], 'a')
    with pytest.raises(ExecutionError):
        validate_delivery(tool.name, result['data'], 'b')
    other = asyncio.run(tool.handler({'workspace': 'b'}, args))
    assert other['status'] == 'waiting_input'
