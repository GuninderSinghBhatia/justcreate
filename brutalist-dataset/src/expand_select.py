from src.recover import *
approved=[0,1,2,3,6,7,8,12,13,14,16,18,19,23,26,27,29,30,32,35,36,39,41,43,45,47,48,49,50,51,54,56,57,58,60,61,62,63,66,67,69,70,72,73,74,75,79,81,82,84,85,86,88,93,95,96,102,108,115,118,121,124,132,135]
checked=json.loads((V/'borderline.json').read_text())
allow={checked[i]['site'] for i in approved}
block=set('plirevue.com store.donetodeathprojects.com link-tin.com babemania.nyc mylacroix.com yuk.digital ruth.wtf froy.me fullyloaded.pro copyshop.site'.split())
out=[]
for r in rows('v2/assessment.jsonl'):
    d=r['site']
    if d in allow and r['reasons']==['weak_match']:
        r.update(reasons=[],override='visual_layout')
    if d in block:r['reasons'].append('host_or_desktop_only')
    if d=='cesardebargue.club':r['note']='Existing held-out outage notice. Never train.'
    out.append(r)
(V/'candidates.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in out))
print(Counter(x['prior'] for x in out if not x['reasons']))
