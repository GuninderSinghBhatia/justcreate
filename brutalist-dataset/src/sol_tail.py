from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from src.sol_batch import limits, EXCLUDED
from src.normalise import normalise_one, State, TIERA, DATA, CACHE, cache_key, now_iso
import json, ctypes, time
s=State()
todo=sorted((p for p in TIERA.glob("*.html") if p.stem not in EXCLUDED and s.get("normalise",p.stem)!="ok"),key=lambda p:p.stat().st_size, reverse=True)
assert len(todo)>80
# Only take the tail of the running queue. The main runner imports cache hits when it reaches them.
tail=todo[:32]
active={}
stop=False
with ThreadPoolExecutor(max_workers=3) as pool:
    while active or (tail and not stop):
        if not stop:
            info=limits()
            left=sum(s.get("normalise",p.stem)!="ok" for p in todo)
            mem=ctypes.create_string_buffer(64)
            ctypes.c_uint32.from_buffer(mem).value=64
            assert ctypes.windll.kernel32.GlobalMemoryStatusEx(mem)
            free=ctypes.c_uint64.from_buffer(mem,16).value//1048576
            used=info['primary']['usedPercent']
            print(now_iso(),left,'remaining',free,'MiB free',used,'percent used')
            stop=left<=50 or used>=88 or info['secondary']['usedPercent']>=80 or free<900
            while not stop and tail and len(active)<(3 if free>=1500 else 1):
                p=tail.pop(0)
                if s.get("normalise",p.stem)!='ok':
                    active[pool.submit(normalise_one,p.stem,'codex')]=p
        if not active: break
        done,_=wait(active,return_when=FIRST_COMPLETED)
        for task in done:
            p=active.pop(task)
            try:
                row=task.result()
                if row['status']!='ok': raise ValueError(row['status'])
                assert (CACHE/(row['cache_key']+'.json')).exists()
                s.set('normalise',p.stem,'ok',json.dumps({'output_tokens':row['output_tokens'],'tierB_bytes':row['tierB_bytes']}))
                with (DATA/'normalise_report.jsonl').open('a',encoding='utf8') as f:
                    print(json.dumps(dict(t=now_iso(),**row)),file=f)
                print(now_iso(),'ok',p.stem,row['output_tokens'])
            except Exception as e:
                print('Stopping extra workers',str(e)[:160])
                stop=True
print('Extra workers finished')
