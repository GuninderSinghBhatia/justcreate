"""Run in the worker environment. Use the same CLIP embedding geometry as the render gate."""
import json
import os
from pathlib import Path
from collections import defaultdict
from statistics import mean
os.environ['HF_HUB_OFFLINE']='1'
import torch
from PIL import Image
import open_clip

DATA=Path(__file__).resolve().parents[1]/'data'
ROOT=DATA/'eval'


def average(items):
    return round(mean(items),4) if items else None


@torch.inference_mode()
def main():
    torch.set_num_threads(4)
    rows=json.loads((ROOT/'metrics.json').read_text())
    sites=sorted({json.loads(s)['site'] for s in (DATA/'final/train.jsonl').read_text(encoding='utf8').splitlines()})
    weights=next((Path.home()/'.cache/huggingface/hub/models--laion--CLIP-ViT-B-32-laion2B-s34B-b79K/snapshots').glob('*/open_clip_model.safetensors'))
    model,_,transform=open_clip.create_model_and_transforms('ViT-B-32',pretrained=str(weights))
    model.eval()
    vectors=defaultdict(list)
    for view,ratio in [('desktop_1440',900/1440),('mobile_390',844/390)]:
        train=torch.stack([torch.load(DATA/'clip_vit_b32'/f'{site}_{view}.png.pt',weights_only=True,map_location='cpu') for site in sites])
        for row in rows:
            key=row['shot']
            shot=ROOT/'shots'/key/(view+'.png')
            if not shot.exists():
                continue
            with Image.open(shot) as image:
                first=image.crop((0,0,image.width,min(image.height,round(image.width*ratio))))
                x=torch.stack([transform(v.convert('RGB').resize((224,224),Image.Resampling.LANCZOS)) for v in (first,image)])
            v=model.encode_image(x,normalize=True)
            vectors[key].append(v)
            sims=(train*v).sum(-1).mean(-1)
            row.setdefault('visual',{})[view]=[sites[int(sims.argmax())],round(float(sims.max()),4)]
    summary={}
    for mode in sorted({r['mode'] for r in rows}):
        subset=[r for r in rows if r['mode']==mode]
        first=[r for r in subset if r['sample']==0]
        distances=defaultdict(list)
        for i,a in enumerate(subset):
            for b in subset[:i]:
                x,y=vectors[a['shot']],vectors[b['shot']]
                if len(x)!=2 or len(y)!=2 or a['errors'] or b['errors']:
                    continue
                sim=float((torch.cat(x)*torch.cat(y)).sum(-1).mean())
                same=a['case']['id']==b['case']['id']
                if not same and a['case'].get('site') and a['case']['site']==b['case'].get('site'):
                    continue
                if same or a['sample']==b['sample']==0:
                    distances['repeat' if same else 'different'].append(1-sim)
                for r,other in [(a,b),(b,a)]:
                    if not same and sim>r.get('similarity',-1):
                        r['similarity']=round(sim,4)
                        r['similar_to']=other['case']['id']
        subset=first
        summary[mode]=dict(count=len(subset),clean=sum(not r['errors'] for r in subset),
            score=average([r['score'] for r in subset]),
            coverage=average([1-len(r['missing'])/len(r['case']['needs']) for r in subset if r['case']['needs']]),
            repeat_distance=average(distances['repeat']),between_distance=average(distances['different']),
            mean_seconds=average([r['seconds'] for r in subset if r.get('seconds') is not None]))
    print(summary)
    (ROOT/'results.json').write_text(json.dumps(dict(rows=rows,summary=summary)),encoding='utf8')
    template=Path(__file__).with_name('eval_view.html').read_text(encoding='utf-8-sig')
    payload=(ROOT/'results.json').read_text().replace('<',chr(92)+'u003c')
    (ROOT/'index.html').write_text(template.replace('/*RESULTS*/',payload),encoding='utf8')


if __name__=='__main__':
    main()
