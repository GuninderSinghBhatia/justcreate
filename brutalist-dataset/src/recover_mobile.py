"""Repair only copies, without clipping horizontal overflow or scaling the page."""
import re,json
from src.render_gate import check, sync_playwright, Tokenizer, Path
from src.briefs import DATA, rows
V=DATA/'v2'
CSS=[
'*,*::before,*::after{box-sizing:border-box;min-width:0!important}img,svg,video,canvas,iframe,input,textarea,select{max-width:100%!important}body{overflow-wrap:anywhere}pre{white-space:pre-wrap!important}',
'body,main,section,article,header,footer,nav,figure,aside,form,div,ul,ol,table{max-width:100%!important}body{width:auto!important}table{table-layout:fixed}h1,h2,h3,p,a,span,li,button{white-space:normal!important;overflow-wrap:anywhere!important}',
'header,footer,nav,main,section,article,ul,div{flex-wrap:wrap!important;grid-template-columns:minmax(0,1fr)!important}figure{margin-inline:0!important}']
def main():
    for d in ['fixed','checks','shots']: (V/d).mkdir(parents=True,exist_ok=True)
    tok=Tokenizer.from_file(str(next(Path('D:/hf-cache').glob('models--Qwen--Qwen3.5-4B/snapshots/*/tokenizer.json'))))
    with sync_playwright() as p:
        browser=p.chromium.launch()
        for r in rows('similarity_all.jsonl'):
            d=r['domain']
            if 'mobile_overflow' not in r['errors'] or r['tokens']>8070 or any('blank' in s for s in r['errors']): continue
            log=V/'checks'/(d+'.json')
            if log.exists(): continue
            src=(DATA/'tierB'/(d+'.html')).read_text(encoding='utf8')
            try:
                for i in range(len(CSS)):
                    patch='<style>@media(max-width:600px){'+''.join(CSS[:i+1])+'}</style>'
                    html=re.sub('</head>',patch+'</head>',src,count=1,flags=re.I)
                    n=len(tok.encode(html,add_special_tokens=False).ids)
                    if n>8070: break
                    res=check(browser,d,html,n,V/'shots'/d)
                    res['errors']=[x for x in res['errors'] if x!='token_cap']
                    if not res['errors']:
                        (V/'fixed'/(d+'.html')).write_text(html,encoding='utf8')
                        res.update(status='repaired',step=i+1)
                        break
                else: pass
                print(d,res['status'] if n<=8070 else 'too_long',flush=True)
                log.write_text(json.dumps(res if n<=8070 else dict(status='too_long')))
            except Exception as e: print(d,str(e)[:120])
        browser.close()
if __name__=='__main__': main()
