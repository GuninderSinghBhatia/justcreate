"""Import one HTML output from a real app or external checkpoint. No network."""
import argparse
import json
import hashlib
from src.eval_generate import ROOT, cases, Path


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('case_id', choices=[c['id'] for c in cases()])
    parser.add_argument('file',type=Path)
    parser.add_argument('--mode',choices=['current','tuned'],default='current')
    parser.add_argument('--sample',type=int,default=0)
    parser.add_argument('--model',default='JustCreate export')
    args=parser.parse_args()
    case=next(c for c in cases() if c['id']==args.case_id)
    raw=args.file.read_text(encoding='utf-8-sig')
    path=ROOT/'runs'/args.mode/(args.case_id+'_'+str(args.sample)+'.json')
    path.parent.mkdir(exist_ok=True,parents=True)
    record=dict(case=case,mode=args.mode,sample=args.sample,model=args.model,seconds=None,
                key=hashlib.sha256(raw.encode()).hexdigest(),finish='import',raw=raw)
    with path.open('x',encoding='utf8') as f:
        json.dump(record,f)


if __name__=='__main__':
    main()
