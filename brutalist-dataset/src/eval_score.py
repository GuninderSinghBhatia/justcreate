"""Offline evaluation. Never insert raw generated code into the review page."""
import hashlib
import json
import re
import sys
from bs4 import BeautifulSoup
from html.parser import HTMLParser
from playwright.sync_api import sync_playwright
from tokenizers import Tokenizer
from src.eval_generate import ROOT, DATA, read, Path
from src.render_gate import check
from src.scanner import scan_html


class Tags(HTMLParser):
    required = set('div section article main aside header footer nav form button script style table ul ol span a figure details dialog h1 h2 h3'.split())

    def __init__(self):
        super().__init__()
        self.stack = []
        self.broken = False

    def handle_starttag(self, tag, attrs):
        if tag in self.required:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.required and (not self.stack or self.stack.pop()!=tag):
            self.broken=True


def grams(code):
    tokens=re.findall(r'[\w-]+|[^\s\w]',code.lower())
    return {hashlib.blake2b(' '.join(tokens[i:i+12]).encode(),digest_size=8).digest()
            for i in range(len(tokens)-11)}


def inspect(code, case):
    tree=BeautifulSoup(code,'html.parser')
    text=tree.get_text(' ',strip=True).lower()
    tags=Tags()
    tags.feed(code)
    tags.close()
    errors=[]
    if not tree.html or not tree.body or not re.search(r'</html>\s*$',code,re.I):
        errors.append('incomplete_document')
    if tags.broken or tags.stack:
        errors.append('tag_mismatch')
    if not tree.select_one('meta[name="viewport"]'):
        errors.append('missing_viewport')
    missing=[]
    for term in case['needs']:
        if not any(word in text for word in term.split('/')):
            if term in ('email','signup') and tree.select_one('input[type=email]'):
                continue
            if term=='search' and tree.select_one('input[type=search]'):
                continue
            missing.append(term)
    cues=[]
    if re.search(r'\balert\s*\(',code):
        cues.append('alert_dialog')
    if tree.select('a[href="#"], a[href=""]'):
        cues.append('placeholder_link')
    if re.search(r'\b(?:lorem ipsum|your company|your brand|insert text)\b',text):
        cues.append('placeholder_copy')
    if len(tree.select('[class*="card"]'))>=3:
        cues.append('card_classes')
    scan=scan_html(code)
    f=scan['features']
    hints={'mono-terminal':f['fonts']['mono'] or tree.pre or re.search('monospace',code,re.I),
           'neo-brutalist':f['hard_borders'] or f['hard_shadows'],
           'swiss-grid':f['grid'] or f['huge_type'],
           'anti-design':f['rotations'] or f['absolute_positioning'] or f['blend_modes'],
           'editorial-brutal':f['fonts']['serif'] or f['longest_text_block']>180,
           'raw-html':f['no_css'] or len(code)<4500}
    return dict(errors=errors,cues=cues,missing=missing,style_hint=bool(hints.get(case['style'])),
                score=scan['brutalism_score'],soft=scan['soft_ui_tells'])


def main():
    path=Path(sys.argv[1]) if len(sys.argv)>1 else next(Path('D:/hf-cache').glob('models--Qwen--Qwen3.5-4B/snapshots/*/tokenizer.json'))
    tok=Tokenizer.from_file(str(path))
    training={r['site']:r['code'] for r in read(DATA/'final/train.jsonl')}
    train={k:grams(v) for k,v in training.items()}
    records=[]
    with sync_playwright() as p:
        browser=p.chromium.launch()
        for source in sorted((ROOT/'runs').glob('*/*.json')):
            row=json.loads(source.read_text(encoding='utf8'))
            key=hashlib.sha256(source.read_bytes()+Path(__file__).read_bytes()).hexdigest()[:20]
            out=ROOT/'shots'/key
            out.mkdir(parents=True,exist_ok=True)
            cached=out/'metrics.json'
            if cached.exists():
                records.append(json.loads(cached.read_text()))
                continue
            code=re.sub(r'^```(?:html)?\s*|\s*```$', '',row['raw'].strip(),flags=re.I)
            stats=inspect(code,row['case'])
            tokens=len(tok.encode(code,add_special_tokens=False).ids)
            try:
                render=check(browser,key,code,tokens,out)
                stats['errors'].extend(render['errors'])
            except Exception as e:
                stats['errors'].append('render_error')
                stats['detail']=str(e)[:200]
            if row['finish']=='length':
                stats['errors'].append('truncated')
            words=grams(code)
            best,site=max((len(words & g)/max(1,len(words)),k) for k,g in train.items())
            result=dict(**row,**stats,tokens=tokens,copy=round(best,4),nearest=site,shot=key)
            cached.write_text(json.dumps(result),encoding='utf8')
            records.append(result)
            print(source.stem,row['mode'],stats['errors'],flush=True)
        browser.close()
    if not records:
        raise SystemExit('No generated records')
    (ROOT/'metrics.json').write_text(json.dumps(records),encoding='utf8')


if __name__=='__main__':
    main()
