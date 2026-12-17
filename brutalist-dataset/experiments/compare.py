import concurrent.futures
import html
import json
from pathlib import Path
import re
import sys
import time

root = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import requests
from playwright.sync_api import sync_playwright
from src.eval_generate import cases, messages
from src.eval_score import inspect
from src.render_gate import check

selected = [case for case in cases() if case['id'] in ('c01','c07','c13','c25')]
modes = ('base', 'tuned', 'tuned-half')
scales = {'base': 0.0, 'tuned': 1.0, 'tuned-half': 0.5}
labels = {'base': 'Original Qwen', 'tuned': 'JustCreate V2 (1.0)', 'tuned-half': 'JustCreate V2 (0.5)'}
dirs = [(case, mode, root / case['id'] / mode) for mode in modes for case in selected]

def generate(job):
    case, mode, out = job
    out.mkdir(parents=True, exist_ok=True)
    record = out / 'response.json'
    if record.exists():
        return
    session = requests.Session()
    session.trust_env = False
    payload = dict(model='qwen35-q4', messages=messages(case, 'base'),
                   max_tokens=3072, seed=42, temperature=.8, top_p=.95,
                   lora=[dict(id=0, scale=scales[mode])])
    started = time.monotonic()
    response = session.post('http://127.0.0.1:18086/v1/chat/completions',
                            json=payload, timeout=600)
    if not response.ok:
        raise RuntimeError(response.text)
    data = response.json()
    record.write_text(json.dumps(dict(payload=payload, response=data, seconds=time.monotonic()-started),
                                indent=2), encoding='utf8')
    print(case['id'], mode, data.get('usage'), flush=True)

def score():
    summary = []
    sections = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for case in selected:
            pairs = []
            for mode in modes:
                out = root / case['id'] / mode
                record = out / 'response.json'
                if not record.exists():
                    continue
                data = json.loads(record.read_text(encoding='utf8'))
                response = data['response']
                choice = response['choices'][0]
                raw = choice['message']['content'] or ''
                code = re.sub(r'^' + chr(96)*3 + r'(?:html)?\s*|\s*' + chr(96)*3 + '$',
                              '', raw.strip(), flags=re.I)
                (out / 'page.html').write_text(code, encoding='utf8')
                report = inspect(code, case)
                tokens = response['usage']['completion_tokens']
                report['errors'].extend(check(browser, case['id'], code, tokens, out)['errors'])
                if choice['finish_reason'] == 'length':
                    report['errors'].append('truncated')
                metrics = dict(id=case['id'], mode=mode, tokens=tokens, seconds=round(data['seconds'],1), **report)
                summary.append(metrics)
                images = []
                for name in ('desktop_1440', 'mobile_390'):
                    image_path = (out / (name + '.png')).relative_to(root).as_posix()
                    images.append(f'<a href="{image_path}"><img src="{image_path}" alt="{mode} {name}"></a>')
                label = labels[mode]
                notes = ', '.join(report['errors']) or 'Render checks passed'
                pairs.append(f'<article><h3>{label}</h3><p>{html.escape(notes)} · {tokens} tokens</p><div class="shots">{"".join(images)}</div></article>')
            sections.append(f'<section><h2>{html.escape(case["brief"].splitlines()[-1])}</h2><div class="pair">{"".join(pairs)}</div></section>')
        browser.close()
    (root / 'metrics.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
    (root / 'comparison.html').write_text('''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>JustCreate V2 comparison</title>
<style>body{font:16px system-ui;margin:24px;background:#f5f4ee;color:#161616}section{border-top:2px solid;margin:32px 0}h2{font-size:19px}.pair,.shots{display:grid;gap:12px}.pair{grid-template-columns:repeat(3,minmax(0,1fr))}.shots{grid-template-columns:3fr 1fr;align-items:start}img{width:100%;border:1px solid #999}article{min-width:0}.shots a{min-width:0}@media(max-width:760px){.pair{grid-template-columns:1fr}}</style>
<h1>JustCreate V2 vs. original Qwen3.5-4B</h1><p>Identical briefs and generation settings. Click a screenshot to see it full size.</p>'''
        + ''.join(sections) + '</html>', encoding='utf8')

if __name__ == '__main__':
    if '--score' not in sys.argv:
        for mode in modes:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(generate, [job for job in dirs if job[1] == mode]))
    score()
