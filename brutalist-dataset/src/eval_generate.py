"""Reproducible local OpenAI-compatible inference. Store raw outputs including failures."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
import time
from pathlib import Path
import requests
from src.common import DATA

ROOT = DATA/'eval'
SYSTEM = """You write brutalist web UIs as a single self-contained HTML file. Return only a complete HTML document with inline CSS and minimal inline JS. No networks, external assets or fonts. Fit 390px and 1440px. Include a viewport meta tag. Keep it under 3000 tokens."""
ART = """ Derive one original visual device from the user's subject and make it organize the page, not just decorate it. Give the headline, content and controls distinct visual rhythms. Use intentional negative space, expressive type and a coherent palette. Replace generic hero sections, equal card grids, stock badges, placeholder copy and filler navigation with specific content. Design the phone composition separately. Keep all text readable and all requested actions usable."""
MODES = ('base','fewshot','directed','tuned','current','concept')


def read(path):
    return [json.loads(line) for line in path.read_text(encoding='utf8').splitlines()]


def cases():
    items = []
    lines = Path(__file__).with_name('challenges.txt').read_text(encoding='utf-8-sig').splitlines()
    for i,line in enumerate(lines):
        style, brief, needs = line.split('|')
        items.append(dict(id=f'c{i+1:02}',style=style,brief=f'[style: {style}]\n{brief}',needs=needs.split(',')))
    for r in read(DATA/'final/test.jsonl'):
        words = re.findall(r'[a-z]+', r['brief'].lower())
        needs = [w for w in ('news','contact','workshop','guestbook','email','password','outage','studio','workroom','signup','runtime','internship','portfolio','music','poster','notice','shop','bulletin','prelaunch','interruption') if w in words]
        items.append(dict(id=r['id'],style=r['sub_style'],brief=r['brief'],needs=needs,site=r['site']))
    return items


# Deliberately hand-directed studies. Never include in matched baseline averages.
CONCEPTS = {
    'c01': """Use one shared sheet of ivory ruled notebook paper as the entire surface. Write a huge crooked green heading in a local cursive font. Circle the swap date in tomato-red with an uneven inline SVG stroke. Align seed names, quantities, and pencil notes on the same horizontal rules. Draw one small botanical sprig in the margin with inline SVG. End with legible pickup instructions. No card grid, tiles, buttons, filters or navigation. At phone width combine each entry into two lines with readable type. Under 1800 tokens.""",
    'c13': """Build this like a bicycle repair manual, with a red parts index and a single exploded-view technical plate. Draw three distinctly shaped bicycle bells with inline SVG paths. Link numbered callouts to three prices and working cart controls in a shared compact parts list. No cards, equal columns, rounded panels, fake nav or gradients. On phones stack the drawing above the list. Under 2300 tokens."""
}


def messages(case, mode):
    msg = [dict(role='system',content=SYSTEM+(ART if mode=='directed' else ''))]
    if mode=='concept':
        msg[0]['content']+=' '+CONCEPTS[case['id']]
    if mode=='fewshot':
        train = [r for r in read(DATA/'final/train.jsonl') if r['brief'].startswith('[style:')]
        train.sort(key=lambda r:abs(len(r['code'])-2600))
        # Only use style metadata if the user supplied it.
        first = next((r for r in train if case['brief'].startswith('[style: '+r['sub_style']+']') and len(r['code'])<7000),train[0])
        second = next(r for r in train if r['sub_style']!=first['sub_style'])
        for r in (first,second):
            msg.extend([dict(role='user',content=r['brief']),dict(role='assistant',content=r['code'])])
    return msg+[dict(role='user',content=case['brief'])]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--modes',nargs='+',choices=MODES,default=['base','fewshot','directed'])
    parser.add_argument('--port',type=int,default=18084)
    parser.add_argument('--model',default='qwen35-q4')
    parser.add_argument('--samples',type=int,default=1)
    parser.add_argument('--all',action='store_true')
    parser.add_argument('--ids',nargs='+')
    args=parser.parse_args()
    items=cases()
    selected=set(args.ids or ['c01','c07','c13','c19','c25','c31']+[items[i]['id'] for i in (36,37,38,40)])
    jobs=[]
    for sample in range(args.samples):
        for case in items:
            if not args.all and case['id'] not in selected:
                continue
            for mode in args.modes:
                if mode!='concept' or case['id'] in CONCEPTS:
                    jobs.append((sample,case,mode))
    def run(job):
        sample,case,mode=job
        session=requests.Session()
        session.trust_env=False
        path=ROOT/'runs'/mode/(case['id']+'_'+str(sample)+'.json')
        path.parent.mkdir(exist_ok=True,parents=True)
        payload=dict(model=args.model,messages=messages(case,mode),max_tokens=4096,
                     seed=42+sample,temperature=.8,top_p=.95)
        key=hashlib.sha256(json.dumps(payload).encode()).hexdigest()
        if path.exists():
            if json.loads(path.read_text(encoding='utf8')).get('key')!=key:
                raise RuntimeError(f'Different settings for {path}, archive old results first')
            return
        start=time.monotonic()
        res=session.post(f'http://127.0.0.1:{args.port}/v1/chat/completions',json=payload,timeout=600)
        res.raise_for_status()
        body=res.json()
        choice=body['choices'][0]
        raw=choice['message']['content']
        record=dict(case=case,mode=mode,sample=sample,key=key,model=args.model,
                    seconds=round(time.monotonic()-start,2),usage=body.get('usage',{}),
                    finish=choice['finish_reason'],raw=raw)
        tmp=path.with_suffix('.tmp')
        tmp.write_text(json.dumps(record),encoding='utf8')
        tmp.replace(path)
        print(mode,case['id'],sample,record['seconds'],record['finish'],len(raw),flush=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(run,jobs))

if __name__=='__main__':
    main()
