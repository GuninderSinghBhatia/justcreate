"""Export real-only site-disjoint splits. Keep one short and one detailed brief per site."""
from collections import Counter
import hashlib
import json
import random
from src.common import DATA
from src.briefs import rows


def split_sites(records):
    rng = random.Random(42)
    remaining = sorted(records, key=lambda x:x['site'])
    rng.shuffle(remaining)
    k = max(1, round(len(records)*.05))
    counts = Counter(r['purpose'] for r in records)
    styles = Counter(r['sub_style'] for r in records)
    groups = {}
    for split in ('test','val'):
        chosen = []
        for i in range(k):
            options = [r for r in remaining if counts[r['purpose']]>1 and styles[r['sub_style']]>1]
            if not options:
                options = remaining
            def priority(r):
                return (sum(r['sub_style']==x['sub_style'] for x in chosen),
                        sum(r['purpose']==x['purpose'] for x in chosen),
                        counts[r['purpose']] if split=='test' and i==0 else 0)
            r = min(options,key=priority)
            chosen.append(r)
            remaining.remove(r)
            counts[r['purpose']]-=1
            styles[r['sub_style']]-=1
        groups[split] = chosen
    groups['train'] = remaining
    return groups


def main():
    labels = rows('briefs.jsonl')
    passed = {r['domain'] for r in rows('gate_pass.jsonl')}
    assert len(labels)==len(passed) and {r['site'] for r in labels}==passed
    dest = DATA/'final'
    dest.mkdir(exist_ok=True)
    seen, briefs = set(), set()
    for split, group in split_sites(labels).items():
        output = []
        for row in group:
            site = row['site']
            assert site not in seen
            seen.add(site)
            code = (DATA/'tierB'/(site+'.html')).read_text(encoding='utf8')
            assert '</html>' in code.lower()
            for i, text in enumerate(row['briefs']):
                uid = hashlib.sha256(f'{site}/{i}'.encode()).hexdigest()[:16]
                if i==1:
                    text = '[style: '+row['sub_style']+']\n'+text
                if text.lower() in briefs:
                    print('Skipping repeated brief',site,i)
                    continue
                briefs.add(text.lower())
                output.append(dict(id=uid,site=site,sub_style=row['sub_style'],purpose=row['purpose'],
                                   brief=text,code=code,synthetic=False))
        random.Random(42).shuffle(output)
        path = dest/(split+'.jsonl')
        path.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in output),encoding='utf8')
        print(split,len(group),len(output))
    assert seen==passed
    for field in ('sub_style','purpose'):
        print(field,Counter(r[field] for r in labels))


if __name__=='__main__':
    main()
