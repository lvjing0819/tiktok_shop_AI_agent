"""Render every frame in selected time intervals, labeled by output time."""
import argparse, subprocess, pathlib, math
p=argparse.ArgumentParser()
p.add_argument('video')
p.add_argument('out',type=pathlib.Path)
p.add_argument('ranges',nargs='+')
args=p.parse_args()
spans=[]
for item in args.ranges:
    a,b=map(float,item.split(':'))
    if not (0<=a<b and math.isfinite(b)):
        p.error(item)
    spans.append((a,b))
args.out.mkdir(parents=True,exist_ok=False)
for i,(a,b) in enumerate(spans):
    vf=(f"trim=start={a}:end={b},showinfo,scale=144:-2,"
        "tile=6x6:padding=2")
    with (args.out/f'{i:02}-times.log').open('w') as log:
        subprocess.run(['ffmpeg','-nostdin','-i',args.video,'-an','-vf',vf,
                        '-fps_mode','passthrough','-q:v','2',str(args.out/f'{i:02}-%03d.jpg')],
                       stderr=log,check=True)
    lines=(args.out/f'{i:02}-times.log').read_text().splitlines()
    pts=[s.split('pts_time:')[1].split()[0] for s in lines if 'pts_time:' in s]
    if not pts or len(list(args.out.glob(f'{i:02}-*.jpg')))!=(len(pts)+35)//36:
        raise SystemExit(f'Incomplete range {a}-{b}')
    print(a,b,len(pts),pts[0],pts[-1])
