"""Build a new version without modifying V1."""
from src.recover import V,rows,source,DATA,Counter
import hashlib,json,random,zipfile,math,re,shutil
from pathlib import Path

def dump(path,records):
    path.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in records),encoding='utf8')

def client_request(text):
    text=text.strip()
    if re.match(r"^(visit|click|join|view|visit|explore|request|listen|see|discover|buy|sign|search|shop|schedule|look|watch|browse|find|access|download|follow|choose|check|read|apply|order|book|review|contact|learn|reserve|navigate|enjoy|submit|experience|play|attend|select|register|enter|scroll|meet|stay|track|filter)\b",text,re.I):
        return "Build a page where visitors can " + text[0].lower()+text[1:]
    return text

def main():
    dst=V/'final'
    dst.mkdir(exist_ok=True)
    audit=rows('v2/candidates.jsonl')
    old={r['site']:r for r in rows('briefs.jsonl')}
    answers=[]
    seen=set()
    sites=set()
    labels=[]
    for r in sorted(audit,key=lambda x:x['prior']!='pass'):
        d=r['site']
        if d in ('ottonassar.com','imal.org'):r['reasons'].append('registration_or_outage')
        if r['reasons']:continue
        if d in old:
            label=old[d]
            records=[x for x in original if x['site']==d]
        else:
            file=V/'refined'/(d+'.json')
            if not file.exists():
                r['reasons'].append('unverified_brief')
                continue
            label=json.loads(file.read_text())
            if d=='studiostudio.be':
                label['briefs'][0]='Build a studio portfolio for books and websites.'
            if d=='gothenburgdesignfestival.se':
                label['briefs']=[b.replace('Formf'+chr(228)+'lt Festival','design festival') for b in label['briefs']]
            html=source(d).read_text(encoding='utf8')
            records=[]
            for i,b in enumerate(label['briefs']):
                b=client_request(b)
                if i==1:
                    b='[style: '+label['sub_style']+']\n'+b
                records.append(dict(id=hashlib.sha256(f'{d}/{i}'.encode()).hexdigest()[:16],site=d,
                    sub_style=label['sub_style'],purpose=label['purpose'],brief=b,code=html,synthetic=False))
        assert len(records)==3
        if any(d.lower() in x['brief'].lower() or x['brief'].lower() in seen for x in records):
            r['reasons'].append('brief_duplicate_or_name')
            continue
        if any(x['code']!=source(d).read_text(encoding='utf8') for x in records):raise ValueError(d)
        seen.update(x['brief'].lower() for x in records)
        sites.add(d)
        labels.append(label)
        answers.extend(records)
    held={r['site'] for r in rows('final/val.jsonl')+rows('final/test.jsonl')}
    assert held<=sites and len(held)==8
    assert len(answers)==len(seen)==len({r['id'] for r in answers})==3*len(sites)
    assert len({x['code'] for x in answers})==len(sites)
    train=[r for r in answers if r['site'] not in held]
    train.sort(key=lambda r:(hashlib.sha256(r['site'].encode()).digest(),r['id']))
    dump(dst/'train.jsonl',train)
    for k in ['val','test']:
        shutil.copyfile(DATA/'final'/(k+'.jsonl'),dst/(k+'.jsonl'))
    dump(V/'labels_final.jsonl',labels)
    for r in audit:r['included']=r['site'] in sites
    dump(V/'audit.jsonl',audit)
    n=len(sites)
    summary=dict(total_sites=n,train_sites=n-8,rows=len(answers),training_rows=len(train),
        retained=Counter(r['prior'] for r in audit if r['included']),
        repaired=sum(r['repair'] and r['included'] for r in audit),
        long_pages=sum(r['tokens']>6000 and r['included'] for r in audit),
        visually_recovered=sum(bool(r.get('override')) and r['included'] for r in audit),
        excluded=Counter(e for r in audit for e in r['reasons']),
        styles=Counter(r['sub_style'] for r in labels))
    print(summary)
    (V/'summary.json').write_text(json.dumps(summary,indent=2))
    (dst/'README.md').write_text(f"""# JustCreate Brutalist V2
Private text-to-HTML dataset. {n} sites, {len(answers)} real-derived examples, no synthetic sites.
Train on {len(train)} rows from {n-8} sites. Original validation and test files are unchanged at four sites each.
The held-out outage example is deliberately retained for comparison. No evaluation sites appear in training.
Use brief as input and code as target. Site, purpose and label are metadata. Labels are estimates.
New briefs were generated locally by Qwen3.5-4B and style tags checked with scanner rules.
Automated screening does not guarantee factual alignment or design quality. Images were replaced with placeholders.
The collection includes {summary['repaired']} responsive rewrites. Longer sequences need an 8192-token context.
Keep all outputs private. Do not use the validation or test examples as few-shot references.
""",encoding='utf8')
    with zipfile.ZipFile(V/'dataset.zip','w',zipfile.ZIP_DEFLATED,compresslevel=9) as z:
        for name in ['README.md','train.jsonl','val.jsonl','test.jsonl']:z.write(dst/name,name)
    with zipfile.ZipFile(V/'dataset.zip') as z:assert z.testzip() is None
    builder=(DATA/'build_kaggle.py').read_text(encoding='utf-8-sig')
    builder=builder.replace("def src(i):return ''.join(old['cells'][i]['source'])",f"""def src(i):
    s=''.join(old['cells'][i]['source'])
    if i==7:s=s.replace('243','{len(train)}').replace('==89','=={n}')
    return s.replace('justcreate-qwen35-lora','justcreate-v2-qwen35-lora')""")
    builder=builder.replace('267 examples',f'{len(answers)} examples').replace('justcreate-brutalist-real.zip','v2/dataset.zip').replace('MAX_LENGTH = 6144','MAX_LENGTH = 8192').replace('in (4096,3072)','in (6144,4096,3072)').replace('16 optimizer updates',f'{math.ceil(len(train)/16)} optimizer updates').replace('JustCreate_Kaggle_Unsloth_Qwen35_4B.ipynb','v2/JustCreate_V2_Kaggle.ipynb').replace('justcreate-qwen35-lora.zip','justcreate-v2-qwen35-lora.zip')
    builder=builder.replace('JustCreate · Train','JustCreate V2 · Train').replace('## 1 · Settings','## 1 · Settings')
    builder=builder.replace('The default runs two epochs.',f'The default runs two epochs on {len(train)} rows at up to 8192 tokens. Use an L4 if available. On T4 the automatic shorter-context retry can omit longer examples.')
    builder=builder.replace("import json, base64, hashlib, ast, textwrap","import json, base64, hashlib, ast, textwrap, lzma")
    builder=builder.replace("base64.b64encode(blob).decode()", "base64.b64encode(lzma.compress(blob)).decode()")
    builder=builder.replace('PACKED = "".join(blocks[i] for i in range(len(blocks)))', 'import lzma\nPACKED = base64.b64encode(lzma.decompress(base64.b64decode("".join(blocks[i] for i in range(len(blocks)))))).decode()')
    (V/'build.py').write_text(builder,encoding='utf8')
    exec(compile(builder,'build.py','exec'),{})
    check=(DATA/'check_kaggle.py').read_text(encoding='utf-8-sig').replace('JustCreate_Kaggle_Unsloth_Qwen35_4B.ipynb','v2/JustCreate_V2_Kaggle.ipynb').replace('justcreate-brutalist-real.zip','v2/dataset.zip').replace('justcreate-qwen35-lora.zip','justcreate-v2-qwen35-lora.zip').replace('==6144:', '>=6144:').replace('All 255',f'All {len(train)+12}')
    check=check.replace("'PACKED','program'", "'import lzma','program'")
    check+="\nprint('Training rows fitting each length', {k:sum(len(x['input_ids'])<=k for x in train_rows) for k in [3072,4096,6144,8192]})\n"
    (V/'validate.py').write_text(check,encoding='utf8')

if __name__=='__main__':
    original=sum([rows('final/'+k+'.jsonl') for k in ['train','val','test']],[])
    main()
