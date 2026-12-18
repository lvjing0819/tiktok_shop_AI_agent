"""Run with python -m scripts.import_jimeng. Originals stay in place."""
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from app.creblock_media import LIB, SOURCE

# Reviewed one-second contact sheets. Never use a prompt as proof of an action.
CUTS = """
4800 0 2 动作 背面拉伸
9051 4 7 穿着效果 牛仔裤正面上身
3645 0 3 痛点 腰腹捏肉
3934 3 6 生活场景 套裙穿搭
5049 8 10 生活场景 坐下演示
5922 0 2 动作 掀衣露腰
9467 5 8 痛点 坐姿腰腹
1748 4 7 穿着效果 黑裙转身
4674 5 7 生活场景 牛仔裤换搭
7456 2 4 动作 黑裙侧转
9223 1 3 穿着效果 肤色侧腰
1413 4 7 穿着效果 长袖短腿背面
3960 6 8 动作 外搭展示
4628 0 3 正脸口播 镜前讲解
6043 1 4 穿着效果 肤色正面
1517 3 6 穿着效果 长袖短腿腰腹
7320 4 7 生活场景 西装牛仔裤
4833 0 3 动作 牛仔裤腰头
7290 2 4 动作 侧后腰
8237 1 4 痛点 牛仔裤扣不上
9135 7 9 穿着效果 牛仔裤背面
1717 5 7 痛点 腰腹勒痕候选
8969 1 3 动作 腋下拉伸
4096 0 2.4 正脸口播 正面讲解
4096 2.4 4.4 痛点 饭后坐姿
4096 4.4 6.8 动作 腰腹弹力
4096 6.8 8.7 痛点 腋下调整
4096 8.7 10.9 穿着效果 长袖手臂
4096 11 12.4 痛点 长指甲解扣
4096 12.4 15 动作 后脱展示
7699 1 4 穿着效果 长袖短腿侧后腰
""".strip().splitlines()


def run():
    LIB.mkdir(exist_ok=True, parents=False)
    rows=[]
    for file in sorted(SOURCE.glob('jimeng-*.mp4')):
        if file.is_symlink():
            continue
        info=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries',
            'stream=codec_type:format=duration','-of','json',file]))
        if not any(s['codec_type']=='video' for s in info['streams']):
            continue
        seconds=float(info['format']['duration'])
        code=file.stem.split('-')[4]
        uid=hashlib.sha256(file.read_bytes()).hexdigest()[:20]
        if any(r['uid']=='ai-'+uid for r in rows):
            continue
        def add(kind, title, start=0, end=seconds, group=''):
            audio=kind=='AI原声'
            key='ai-'+uid+('' if kind=='AI原片' else '-audio' if audio else f'-{start}-{end}')
            name=file.name
            if kind!='AI原片':
                name=key+('.m4a' if audio else '.mp4')
                if not (LIB/name).exists():
                    with tempfile.TemporaryDirectory(dir=LIB) as tmp:
                        args=['-vn','-c:a','aac'] if audio else ['-c:v','libx264','-preset','veryfast','-c:a','aac']
                        subprocess.run(['ffmpeg','-v','error','-ss',str(start),'-i',file,'-t',str(end-start),
                                        *args,'-movflags','+faststart',Path(tmp)/name],check=True)
                        (Path(tmp)/name).replace(LIB/name)
            rows.append(dict(uid=key,id=code,category='AI_'+(group or kind),type=kind,title=title,
                path=name,time=f'{start}–{end:.3f} 秒',tags=group,source_id=uid,
                prompt=file.stem.split('-',5)[-1],note='即梦 '+code+' · '+('画面抽样，使用前核对动作与声音' if group else kind)))
        add('AI原片','即梦 '+code)
        if any(s['codec_type']=='audio' for s in info['streams']):
            add('AI原声','即梦 '+code+' 原声')
        for line in CUTS:
            number,a,b,group,title=line.split()
            if number==code and float(b)<=seconds and file.name.startswith('jimeng-2026-12-'):
                add('AI片段',title,float(a),float(b),group)
    if not rows:
        raise RuntimeError('未读到即梦原片，保留之前的索引')
    with tempfile.NamedTemporaryFile('w',dir=LIB,delete=False) as out:
        json.dump(rows,out,ensure_ascii=False,indent=2)
    Path(out.name).replace(LIB/'index.json')
    from collections import Counter
    print(Counter(r['type'] for r in rows))


if __name__=='__main__':
    run()
