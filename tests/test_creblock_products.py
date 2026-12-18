import pytest
from app import creblock_products as mx

def fixture():
    return dict(id='10',title='Body',status='ACTIVATE',description='<p>Hola</p><img src="https://p16-oec-sg.ibyteimg.com/detail?sign=tmp">',
        skus=[dict(id=x,price=dict(currency='MXN',sale_price='768',tax_exclusive_price='0')) for x in ['11','12']])

def test_price_levels_and_missing():
    base=dict(id='4',status='ONGOING',activity_type='FIXED_PRICE',begin_time=10,end_time=20)
    prize=dict(currency='MXN',amount='225')
    one=dict(**base,product_level='VARIATION',products=[dict(id='10',skus=[dict(id='11',activity_price=prize)])])
    both=dict(**base,product_level='PRODUCT',products=[dict(id='10',activity_price=prize)])
    result=mx.profile(fixture(),mx.promotions([one]))
    assert result['description']=='Hola'
    assert [len(s['offers']) for s in result['skus']]==[1,0]
    assert all(s['original']=='768' for s in result['skus'])
    assert all(s['offers'][0]['amount']=='225' for s in mx.profile(fixture(),mx.promotions([both]))['skus'])
    both['status']='EXPIRED'
    assert not mx.promotions([both])
    assert 'sign=' not in str(result)

def test_img_host():
    for u in ['http://localhost/p','https://ibyteimg.com.example.org/foo','https://127.0.0.1/foo','file:///tmp/x']:
        assert mx.image_key(u) is None

def test_snapshot_isolation(tmp_path,monkeypatch):
    monkeypatch.setattr(mx.cb,'HOME',tmp_path)
    monkeypatch.setattr(mx,'shops',lambda:{'mx':{},'mx2':{}})
    mx.save('mx',[fixture()],[],'',1,(0,0))
    assert not mx.read('mx2')['products']
    with pytest.raises(ValueError):
        mx.save('mx',[],[],'',2,(0,0))
    assert mx.read('mx')['products'][0]['title']=='Body'
    with pytest.raises(mx.api.ShopError):
        mx.save('other',[fixture()],[],'',3,(0,0))


def test_analysis_survives_price_not_design_change(tmp_path,monkeypatch):
    from app import creblock_analysis as an
    monkeypatch.setattr(mx.cb,'HOME',tmp_path)
    monkeypatch.setattr(mx,'shops',lambda:{'mx':{'id':'mx'}})
    p=fixture()
    p['main_images']=[{'urls':['https://p16-oec-sg.ibyteimg.com/front']}]
    mx.save('mx',[p],[],'',1,(0,0))
    item=dict.fromkeys(an.FIELDS,'样本')
    item.update(id='10',fingerprint=an.fingerprint(mx.profile(p,{})),review='图文可参考',refs=[1])
    with mx.cb.connection() as db:
        with pytest.raises(ValueError):
            an.apply(db,'mx',[dict(item,refs=[2])])
        an.apply(db,'mx',[item])
    p['skus'][0]['price']['sale_price']='123'
    mx.save('mx',[p],[],'',2,(0,0))
    assert mx.read('mx')['products'][0]['analysis']['name']=='样本'
    # The local preview may still have a pre-analysis sync process running.
    import json
    with mx.cb.connection() as db:
        for title,same in [('Body',True),('Other',False)]:
            row=mx.profile(dict(p,title=title),{})
            db.execute('INSERT OR REPLACE INTO cb_mx_products VALUES(?,?,?,?)',
                       ('mx','10',json.dumps(row),2))
            saved=json.loads(db.execute('SELECT data FROM cb_mx_products').fetchone()[0])
            assert ('analysis' in saved)==same
            assert bool(saved.get('reviewNeeded'))!=same
    p['title']='Changed neckline'
    mx.save('mx',[p],[],'',3,(0,0))
    updated=mx.read('mx')['products'][0]
    assert updated['reviewNeeded'] and 'analysis' not in updated
    with mx.cb.connection() as db,pytest.raises(ValueError):
        an.apply(db,'mx',[item])
