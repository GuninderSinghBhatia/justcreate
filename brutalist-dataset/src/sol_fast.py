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
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    from src.normalise import normalise_one, UsageLimitHit, spent_usd
    def log(*args):
        print(now_iso(), *args, flush=True)
        with (DATA/'sol_full.out').open('a', encoding='utf8') as stream:
            print(now_iso(), *args, file=stream)
    failures=0
    active={}
    check_at=0
    stopped=None
    delay_until=0
    with ThreadPoolExecutor(max_workers=8) as pool, (DATA/'normalise_report.jsonl').open('a',encoding='utf8') as report:
        while pending or active:
            if pending and not stopped and not delay_until and time.time()>=check_at:
                for attempt in range(4):
                    try:
                        info=limits()
                        break
                    except Exception:
                        if attempt==3: raise
                        time.sleep(10)
                short,week=info['primary'],info['secondary']
                used=short['usedPercent']
                log(len(pending)+len(active),'pending, usage',used,week['usedPercent'])
                check_at=time.time()+30
                if week['usedPercent']>=85:
                    stopped='Stopping at weekly reserve'
                elif used>=100:
                    delay_until=short['resetsAt']+65
                elif spent_usd()>=80:
                    stopped='Cost cap reached'
                workers=1 if used>=99 else 4 if used>=96 else 8
            while pending and not stopped and not delay_until and len(active)<workers:
                domain=pending.pop(0)
                active[pool.submit(normalise_one, domain, 'codex')]=domain
            if not active:
                if stopped:
                    log(stopped)
                    return
                if delay_until:
                    log('Waiting for five-hour reset', round(delay_until-time.time()))
                    if not 0<delay_until-time.time()<19000:
                        raise RuntimeError('Invalid reset')
                    while time.time()<delay_until:
                        time.sleep(min(30,max(0,delay_until-time.time())))
                    delay_until=check_at=0
                    continue
                break
            done,_=wait(active,timeout=30,return_when=FIRST_COMPLETED)
            for task in done:
                domain=active.pop(task)
                try:
                    row=task.result()
                except UsageLimitHit:
                    pending.insert(0,domain)
                    if used>=85:
                        delay_until=short['resetsAt']+90
                    else:
                        stopped='Unexpected account limit'
                    continue
                except Exception as exc:
                    row=dict(domain=domain,status='error',detail=str(exc)[:300])
                failures=failures+1 if row['status']=='error' else 0
                if failures>=5:
                    stopped='Five consecutive errors'
                state.set('normalise',domain,row['status'],json.dumps({k:row.get(k) for k in ('output_tokens','tierB_bytes','detail')}))
                print(json.dumps(dict(t=now_iso(),**row)),file=report,flush=True)
                log(row['status'],domain,row.get('output_tokens'),len(active),'other active')
    log('Finished',state.counts('normalise'))
    subprocess.run([sys.executable,'-m','src.scanner','--tier','tierB','--scope','all'],check=True,stdout=subprocess.DEVNULL)


if __name__=='__main__':
    main()
