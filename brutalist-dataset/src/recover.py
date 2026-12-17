import re,json,math
from bs4 import BeautifulSoup
from PIL import Image, ImageFilter, ImageChops
from src.briefs import DATA,rows
from src.recover_mobile import V
from collections import Counter

def edges(path):
    with Image.open(path) as im:
        g=im.convert('L').resize((240,320))
        diff=ImageChops.difference(g,g.filter(ImageFilter.GaussianBlur(2)))
        return list(diff.resize((6,8),Image.Resampling.BOX).get_flattened_data())
def align(a,b):
    x,y=edges(a),edges(b)
    return sum(i*j for i,j in zip(x,y))/max(1,math.sqrt(sum(i*i for i in x)*sum(j*j for j in y)))
def source(d):
    p=V/'fixed'/(d+'.html')
    return p if p.exists() else DATA/'tierB'/p.name

def assess(r):
    d=r['domain']
    repaired=source(d).parent==V/'fixed'
    shots=(V/'shots' if repaired else DATA/'screenshots')/d
    errs=set(r['errors'])-{'token_cap'}
    n=r['tokens']
    if repaired:
        errs.discard('mobile_overflow')
        n=json.loads((V/'checks'/(d+'.json')).read_text())['tokens']
    raw=source(d).read_text(encoding='utf8')
    soup=BeautifulSoup(raw,'html.parser')
    text=soup.get_text(' ',strip=True)
    reason=[]
    if errs:reason.extend(sorted(errs))
    if n>8070:reason.append('length')
    if not re.search(r'</html>\s*$',raw,re.I): reason.append('cut')
    if len(text)<1500 and re.search(r'website (?:suspended|does not exist)|domain (?:is )?for sale|buy this domain|domain parked|parked domain|domain registration has expired|fatal error|challenge attempts exceeded|^not found|^registration expired|server default|403 forbidden|unknown domain|domain suspended|default web site page|account suspended|checking your browser|bad gateway|^index of /|access denied|domain has expired|error 404|404 (?:page )?not found|^just a moment',text,re.I):reason.append('host')
    if d in ('ipcalf.com',):reason.append('no_design')
    if len(text)<12 and not soup.select('svg,canvas,article,figure,button,form'):reason.append('empty')
    if re.search(r'<\|(?:im_start|im_end)\|>',raw):reason.append('special_tokens')
    metrics=[]
    for name in ['desktop_1440','mobile_390']:
        sim=r['clip'][name]
        edge=align(shots/(name+'.png'),DATA/'raw'/d/(name+'.jpg'))
        metrics.append((round(edge,3),round(sim['cosine'],3),sim['rank']))
    # Require a matching original or consistent spatial distribution in both views.
    good=sum(c>=.56 or rank<=30 or (e>=.67 and c>=.40) for e,c,rank in metrics)
    if r['status']!='pass' and not (good==2 or (good and max(c for e,c,k in metrics)>=.68 and min(c for e,c,k in metrics)>=.36)):
        reason.append('weak_match')
    return dict(site=d,prior=r['status'],tokens=n,repair=repaired,reasons=reason,visual=metrics)
if __name__=='__main__':
    with (V/'assessment.tmp').open('w') as f:
        for r in rows('v2/clip.jsonl'):
            print(json.dumps(assess(r)),file=f,flush=True)
    (V/'assessment.tmp').replace(V/'assessment.jsonl')
    a=rows('v2/assessment.jsonl')
    print(Counter(x['prior'] for x in a if not x['reasons']),Counter(e for x in a for e in x['reasons']))
    print([(x['site'],x['reasons']) for x in a if x['prior']=='pass' and x['reasons']])
