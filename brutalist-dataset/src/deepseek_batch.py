import sys,os
from src import normalise as n
from src.sol_batch import EXCLUDED
os.environ["OPENCODE_CONFIG_CONTENT"]='{"permission":{"*":"deny"},"share":"disabled"}'
assert n.OPENCODE_MODEL=="opencode/deepseek-v4.1-flash-free"
state=n.State()
pending=[p.stem for p in sorted(n.TIERA.glob("*.html"),key=lambda p:p.stat().st_size) if p.stem not in EXCLUDED and not (n.TIERB/p.name).exists() and state.get("normalise",p.stem)!="ok"]
if pending:
    assert len(pending)<=195
    sys.argv=["normalise","--backend","opencode","--workers","6","--cap-usd","80","--scope",",".join(pending)]
    n.main()
