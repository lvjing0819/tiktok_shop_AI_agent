"""Product evidence and filming notes. No platform writes."""
import hashlib
import json
import time

REVIEW = {'图文可参考','图文冲突','证据不足','草稿待核'}
FIELDS = ('name','shape','claim','audience','scene','pain','hook','shot','avoid','motion')


SOURCE_KEYS=('title','description','main','detail','attributes','status')


def fingerprint(product):
    # Ignore commercial changes. A new colour/size by itself is not a new design.
    source={k:product.get(k) for k in SOURCE_KEYS}
    source['variants']=sorted({s['image'] for s in product.get('skus',[]) if s.get('image')})
    return hashlib.sha256(json.dumps(source,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS cb_mx_analysis(
        shop TEXT, product TEXT, fingerprint TEXT, data TEXT NOT NULL,
        PRIMARY KEY(shop,product,fingerprint))""")


def preserve_on_replace(db):
    """Preserve evidence on a full row replacement by an older sync worker."""
    db.execute("""CREATE TABLE IF NOT EXISTS cb_mx_review_source(
        shop TEXT, product TEXT, fingerprint TEXT, evidence TEXT NOT NULL,
        PRIMARY KEY(shop,product))""")
    def projection(expr):
        fields=[f"json_extract({expr},'$.{key}')" for key in SOURCE_KEYS]
        fields.append(f"""(SELECT json_group_array(img) FROM (
            SELECT DISTINCT json_extract(value,'$.image') AS img
            FROM json_each({expr},'$.skus') WHERE img IS NOT NULL ORDER BY img))""")
        return 'json_array('+','.join(fields)+')'
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS cb_mx_keep_review
        AFTER INSERT ON cb_mx_products
        WHEN json_extract(NEW.data,'$.analysis') IS NULL
          AND json_extract(NEW.data,'$.reviewNeeded') IS NULL
          AND EXISTS (SELECT 1 FROM cb_mx_review_source WHERE shop=NEW.shop AND product=NEW.product)
        BEGIN
            UPDATE cb_mx_products SET data=(
                SELECT CASE WHEN r.evidence={projection('NEW.data')}
                    THEN json_set(NEW.data,'$.analysis',json(a.data))
                    ELSE json_set(NEW.data,'$.reviewNeeded',json('true')) END
                FROM cb_mx_review_source r JOIN cb_mx_analysis a USING(shop,product,fingerprint)
                WHERE r.shop=NEW.shop AND r.product=NEW.product
            ) WHERE shop=NEW.shop AND product=NEW.product;
        END""")
    return projection('data')


def attach(db,shop,product):
    schema(db)
    row=db.execute('SELECT fingerprint,data FROM cb_mx_analysis WHERE shop=? AND product=? '
                   'ORDER BY fingerprint=? DESC LIMIT 1',(shop,product['id'],fingerprint(product))).fetchone()
    if row:
        if row[0]==fingerprint(product):
            product['analysis']=json.loads(row[1])
        else:
            product.pop('analysis',None)
            product['reviewNeeded']=True


def apply(db,shop,items):
    schema(db)
    projection=preserve_on_replace(db)
    seen=set()
    for item in items:
        pid=item['id']
        if pid in seen:
            raise ValueError('重复商品')
        seen.add(pid)
        row=db.execute('SELECT data FROM cb_mx_products JOIN cb_mx_sync USING(shop,synced) '
                       'WHERE shop=? AND product=?',(shop,pid)).fetchone()
        if not row:
            raise ValueError('商品不在当前店铺')
        p=json.loads(row[0])
        if item['fingerprint']!=fingerprint(p):
            raise ValueError('图片或商品信息已更新，请重新核对')
        if item['review'] not in REVIEW or any(not isinstance(item.get(k),str) or not item[k].strip() for k in FIELDS):
            raise ValueError('分析字段不完整')
        if p['status']!='ACTIVATE' and item['review']=='图文可参考':
            raise ValueError('非在售商品不可标为可参考')
        refs=item['refs']
        if not refs and item['review']!='证据不足':
            raise ValueError('缺图时只可登记证据不足')
        if any(type(i)!=int or not 1<=i<=len(p['main']) for i in refs):
            raise ValueError('主图编号无效')
        analysis={k:item[k] for k in (*FIELDS,'review','refs','fingerprint')}
        analysis['at']=int(time.time())
        analysis['code']=item.get('code','')
        db.execute('INSERT OR REPLACE INTO cb_mx_analysis VALUES(?,?,?,?)',
                   (shop,pid,item['fingerprint'],json.dumps(analysis,ensure_ascii=False)))
        db.execute(f"""INSERT OR REPLACE INTO cb_mx_review_source
                       SELECT shop,product,?,{projection} FROM cb_mx_products
                       WHERE shop=? AND product=?""",(item['fingerprint'],shop,pid))
        p.pop('reviewNeeded',None)
        p['analysis']=analysis
        db.execute('UPDATE cb_mx_products SET data=? WHERE shop=? AND product=?',
                   (json.dumps(p,ensure_ascii=False),shop,pid))
    return len(seen)
