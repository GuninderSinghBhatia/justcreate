"""Follow a single Sol job, reusing cached render results until the last page."""
import subprocess
import sys
import time
import json
from collections import Counter
from pathlib import Path
from src.common import DATA, now_iso


def main():
    worker = Path("../apps/worker/.venv/Scripts/python.exe").resolve()
    previous = set()
    while True:
        pages = {p.name for p in (DATA / "tierB").glob("*.html")}
        log = (DATA / "sol_full.out").read_text(encoding="utf8", errors="replace")
        ended = "Finished " in log or "Stopping at weekly reserve" in log or (DATA / "sol_full.err").stat().st_size > 0
        if len(pages - previous) >= 15 or ended or (pages != previous and "Waiting" in (log.splitlines() or [""])[-1]):
            print(now_iso(), "Checking", len(pages), flush=True)
            for python, stage in [(sys.executable, "render_gate"), (worker, "similarity")]:
                with (DATA / (stage + ".out")).open("w") as output:
                    subprocess.run([python, "-u", "-m", "src." + stage, "--scope", "all"], stdout=output, check=True)
            rows = [json.loads(s) for s in (DATA / "similarity_all.jsonl").read_text().splitlines()]
            print(now_iso(), Counter(r["status"] for r in rows), flush=True)
            previous = pages
            if ended:
                break
        time.sleep(60)


if __name__ == "__main__":
    main()
