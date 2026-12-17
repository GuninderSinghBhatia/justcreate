"""Write a private offline screenshot viewer and separate JSONL manifests."""
import json
from pathlib import Path

PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>JustCreate / Render review</title>
<style>
*{box-sizing:border-box}body{font:16px system-ui;margin:0;background:#eee;color:#101010}
header{background:#191919;color:white;padding:16px 3vw;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
strong{margin-right:auto;letter-spacing:-.04em;font-size:22px}button,select{padding:9px;font:inherit;cursor:pointer}
main{padding:0 3vw}h1{font-size:clamp(22px,3vw,42px);overflow-wrap:anywhere;margin:14px 0 4px}
#info{font:14px monospace;line-height:1.7}section{display:grid;grid-template-columns:1fr 1fr;gap:12px}
figure{margin:14px 0;min-width:0}img{display:block;width:100%;background:white}
figcaption{background:#d7f66b;font-weight:bold;padding:10px}
</style>
<header><strong>JUSTCREATE / Render review</strong>
<select id="queue" aria-label="Result"></select><select id="size" aria-label="Screen width"><option value="desktop_1440">Desktop</option><option value="mobile_390">Mobile</option></select>
<button id="prev">Previous</button><span id="position"></span><button id="next">Next</button></header>
<main><h1></h1><div id="info"></div><section><figure><figcaption>Original</figcaption><img id="original" alt="Original screenshot"></figure>
<figure><figcaption>Tier B</figcaption><img id="rewrite" alt="Rewritten screenshot"></figure></section></main>
<script>
const rows=DATA_ROWS, el=id=>document.getElementById(id);
let i=0;
for(const status of ['review','reject','pass','error']){
 const count=rows.filter(r=>r.status===status).length;
 if(count)el('queue').add(new Option(status.toUpperCase()+' ('+count+')',status));
}
function show(delta=0){
 const list=rows.filter(r=>r.status===el('queue').value);
 if(!list.length)return;
 i=(i+delta+list.length)%list.length;
 const row=list[i], size=el('size').value, domain=encodeURIComponent(row.domain);
 el('position').textContent=(i+1)+' / '+list.length;
 document.querySelector('h1').textContent=row.domain;
 el('info').textContent=[(row.tokens??'?')+' tokens','CLIP '+(row.clip?.[size]?.cosine??'missing'),
 'RGB distance '+(row.rgb_distance?.[size]??'missing'),...row.errors].join('  |  ');
 el('original').src='raw/'+domain+'/'+size+'.jpg';
 el('rewrite').src='screenshots/'+domain+'/'+size+'.png';
 window.scrollTo(0,0);
}
el('queue').onchange=()=>{i=0;show()};el('size').onchange=()=>show();
el('prev').onclick=()=>show(-1);el('next').onclick=()=>show(1);
document.onkeydown=e=>{if(e.target.tagName==='SELECT')return;if(e.key==='ArrowRight')show(1);if(e.key==='ArrowLeft')show(-1)};
show();
</script>"""


def export(rows, folder: Path):
    for status in ('pass', 'review', 'reject', 'error'):
        path = folder / ('gate_' + status + '.jsonl')
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows if r["status"] == status), encoding='utf8')
    payload = json.dumps(rows).replace('<', '\\u003c')
    (folder / "review.html").write_text(PAGE.replace('DATA_ROWS', payload), encoding='utf8')


if __name__ == "__main__":
    folder = Path(__file__).resolve().parents[1] / 'data'
    export([json.loads(line) for line in (folder / 'similarity_all.jsonl').read_text().splitlines()], folder)
