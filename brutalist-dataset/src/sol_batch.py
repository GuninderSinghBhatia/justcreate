import subprocess,shutil,json
def limits():
    proc=subprocess.Popen([shutil.which('codex'),'app-server'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,encoding='utf8')
    try:
        for i,(method,params) in enumerate([('initialize',{'clientInfo':{'name':'dataset','version':'1.0'}}),('account/rateLimits/read',{})],1):
            print(json.dumps(dict(method=method,id=i,params=params)),file=proc.stdin,flush=True)
            for line in proc.stdout:
                msg=json.loads(line)
                if msg.get('id')==i:
                    if 'error' in msg: raise ValueError(msg['error'].get('message'))
                    break
            else: raise ValueError('No usage response')
        return msg['result']['rateLimits']
    finally:
        proc.stdin.close()
        proc.wait(timeout=8)

import sys
import time
from src.common import DATA, State, select_rows, now_iso

# Keep the raw files for audit. Exclude known host errors and an empty directory index.
EXCLUDED = {'switchbladegrassland.121.lt','egy-boy.com','massa.ws','pariaradikal.de'}

def main():
    state=State()
    pending=[r['domain'] for r in select_rows("all") if r['domain'] not in EXCLUDED
             and (DATA/'tierA'/(r['domain']+'.html')).exists()
             and state.get("normalise",r['domain'])!='ok']
    pending.sort(key=lambda d:(DATA/'tierA'/(d+'.html')).stat().st_size)
    failures=0
    while pending:
        for attempt in range(4):
            try:
                info=limits()
                break
            except Exception:
                if attempt==3: raise
                time.sleep(20)
        short,week=info['primary'],info['secondary']
        used=short['usedPercent']
        print(now_iso(),len(pending),'pending, usage',used,week['usedPercent'],flush=True)
        if week['usedPercent']>=85:
            print("Stopping at weekly reserve")
            return
        if used>=100:
            delay=short['resetsAt']-time.time()+60
            if not 0<delay<19000:
                raise RuntimeError('Check usage reset time')
            print('Waiting for five-hour reset',round(delay),'seconds',flush=True)
            time.sleep(delay)
            continue
        batch=pending[:(1 if used>=99 else 3 if used>=95 else 5)]
        proc=subprocess.run([sys.executable,'-u','-m','src.normalise','--scope',','.join(batch),
                             '--backend','codex','--workers',str(len(batch)),'--cap-usd','80'],
                             stdout=subprocess.PIPE,stderr=subprocess.STDOUT,encoding='utf8',errors='replace')
        print(proc.stdout,flush=True)
        if 'usage limit hit' in proc.stdout:
            pending=[d for d in pending if state.get('normalise',d)!='ok']
            delay=short['resetsAt']-time.time()+90
            if not 0<delay<19000 or used<90:
                raise RuntimeError('Unexpected account limit')
            print('Limit reached. Waiting',round(delay),'seconds',flush=True)
            time.sleep(delay)
            continue
        if proc.returncode or any(x in proc.stdout for x in ('cap reached','errors in a row')):
            raise RuntimeError("Normaliser stopped")
        for domain in batch:
            failures=0 if state.get("normalise",domain)=='ok' else failures+1
            if failures>=5:
                raise RuntimeError("Five consecutive failures")
        pending=pending[len(batch):]
    print('Finished',state.counts('normalise'),flush=True)
    subprocess.run([sys.executable,'-m','src.scanner','--tier','tierB','--scope','all'],check=True,stdout=subprocess.DEVNULL)

if __name__=='__main__':
    main()
