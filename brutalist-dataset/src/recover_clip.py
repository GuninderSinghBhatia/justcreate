"""Refresh CLIP checks for repaired outputs only; compare across the full candidate pool."""
import os,json,torch
os.environ['HF_HUB_OFFLINE']='1'
from pathlib import Path
from PIL import Image
import open_clip
D=Path('data')
V=D/'v2'
torch.set_num_threads(3)
cache=D/'clip_vit_b32'
records=list(map(json.loads,(D/'similarity_all.jsonl').read_text().splitlines()))
weights=next((Path.home()/'.cache/huggingface/hub/models--laion--CLIP-ViT-B-32-laion2B-s34B-b79K/snapshots').glob('*/open_clip_model.safetensors'))
model,_,prep=open_clip.create_model_and_transforms('ViT-B-32',pretrained=str(weights))
model.eval()
matrices=[]
with torch.inference_mode():
    for size,ratio in [('desktop_1440',900/1440),('mobile_390',844/390)]:
        orig=[]; generated=[]
        for row in records:
            site=row['domain']
            def get(ext):
                return torch.load(cache/f'{site}_{size}.{ext}.pt',map_location='cpu',weights_only=True)
            orig.append(get('jpg'))
            if not (V/'fixed'/(site+'.html')).exists():
                generated.append(get('png'))
                continue
            with Image.open(V/'shots'/site/(size+'.png')) as img:
                views=[img.crop((0,0,img.width,min(img.height,round(img.width*ratio)))),img]
                inputs=torch.stack([prep(v.convert('RGB').resize((224,224),Image.Resampling.LANCZOS)) for v in views])
            generated.append(model.encode_image(inputs,normalize=True))
        a=torch.stack(generated)
        scores=torch.einsum('ivd,jvd->ij',a,torch.stack(orig))/2
        matrices.append(torch.einsum('ivd,jvd->ij',a,a)/2)
        for i,r in enumerate(records):
            r['clip'][size]=dict(cosine=round(scores[i,i].item(),4),rank=int((scores[i]>scores[i,i]).sum())+1)
(V/'clip.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in records))
scores=torch.minimum(*matrices)
pairs=[(records[i]['domain'],records[j]['domain'],round(scores[i,j].item(),4)) for i,j in torch.triu(scores>=.96,diagonal=1).nonzero().tolist()]
print(pairs[:20])
(V/'pairs.json').write_text(json.dumps(pairs))
