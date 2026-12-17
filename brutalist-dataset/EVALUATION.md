# JustCreate design evaluation

Open data/eval/index.html in a local browser. It uses screenshots, never live generated markup.
Start blind. Score originality, hierarchy, usability and brief fit, then pick the design you would keep.
The visible numbers are automatic diagnostics. Human ratings start empty. Export ratings before
moving the file. Do not treat a scanner score or CLIP distance as a creativity rating.

## Pilot findings

40 local Qwen3.5-4B Q4_K_M generations and 80 screenshots. No tuned or production model was scored.
The table compares first samples for the same ten prompts. The additional ten outputs are repeats and
custom studies. All ratings are initially empty.

| Prompt | Clean | Mobile overflow | Keyword coverage | Rule score | Alert cue |
|---|---:|---:|---:|---:|---:|
| Plain | 4/10 | 5 | 72% | 76.7 | 2 |
| Two training examples | 6/10 | 3 | 83% | 83.8 | 2 |
| Art direction | 8/10 | 1 | 90% | 83.7 | 5 |

Art direction reduced overflow in this small pilot. Five outputs used alerts, so independently test
whether controls change state. Keyword coverage does not measure completion or design quality.
In c01, the first three layouts used cards for a handwritten seed inventory. Specifying a ruled
ledger produced a distinctive composition, though the type was small. In c13 the technical drawing
was too small and product cards returned. Both concept studies passed the automatic checks.
The results support testing explicit composition plans and mobile constraints before fine-tuning.
Have reviewers compare legibility and task completion as well as novelty. Avoid optimizing the
scanner score as a proxy for creativity.

The existing board pipeline in ../apps/worker/worker/spec.py writes a DESIGN.md specification.
It may fall back to draft sections. This pilot does not diagnose a particular production output.
For an end-to-end diagnosis, capture the exact brief, selected references, generated spec and
fallback status, then import the resulting HTML under the corresponding case. Compare the same
renderer with and without the spec to isolate its effect.

## Scope

The core pilot uses one brief per held-out site and six original tasks, one per sub-style.
The full set includes the other eight test briefs plus 30 more challenges. Test site variants are
correlated. Report the number of sites as well as the number of prompts. Keep this set out of training.
The two hand-directed concept studies provide extra composition guidance and are exploratory.
Only compare like-for-like prompts and seeds. A fine-tuned checkpoint has not been trained here.

## Local commands

From the dataset directory in PowerShell with the existing virtual environments installed:

    .\eval_local.ps1
    .\eval_local.ps1 --ids c01 c13 --samples 2 --modes base directed fewshot concept
    .\eval_report.ps1

For the full baseline use .\eval_local.ps1 --all followed by .\eval_report.ps1.
Generation uses a temporary llama.cpp server bound to 127.0.0.1:18084, a checksum-verified
unsloth/Qwen3.5-4B-GGUF Q4_K_M file under data/eval/model/verified.gguf, and the installed
Unsloth CUDA libraries. Point the two paths at your own installation on a different machine.
Four requests run concurrently. Times include queue contention. Max generation is 4096 tokens,
temperature 0.8, top-p 0.95, seed 42 plus sample index, thinking disabled.
The base prompt specifies format, size and responsive constraints. Few-shot adds two short examples
from the training split. Directed adds a generic art-direction instruction.
Inspect src/eval_generate.py for exact prompts and src/challenges.txt for original briefs.

For a tuned model served separately on local port 18085, use the same prompt and settings:

    .\.venv\Scripts\python.exe -m src.eval_generate --port 18085 --model YOUR_CHECKPOINT --modes tuned
    .\eval_report.ps1

To compare actual HTML exported by another app for the same prompt:

    .\.venv\Scripts\python.exe -m src.eval_import c01 path\to\seed-exchange.html --mode current
    .\eval_report.ps1

Import requires a matching case ID. Keep DESIGN.md separate. Those are reference specifications,
not the generated page. Archive data/eval/runs before comparing another checkpoint in the same slot.
Never upload private files. Reports and model weights live under gitignored data/.

## Interpreting results

- Clean means no detected console/runtime failure, blocked request, blank screenshot, mobile overflow,
  obvious required-tag mismatch, missing viewport, truncation or token cap violation. This is a
  targeted sanity check, not a complete HTML validator. The reported count uses first samples.
- Keyword coverage is lexical. A synonym can miss and a nonfunctional button can pass. Style cues
  are simple CSS checks. Verify requested actions by hand before shipping. Alert and card cues are
  review flags, not automatic failures.
- Code overlap is the maximum fraction of generated 12-token shingles shared with a training page.
  Visual matches compare each generated view against 81 training sites using local OpenCLIP.
  These signals indicate similarity, not proof of copying.
- Layout distance averages one minus cosine similarity across different clean tasks, omitting two
  prompts for the same held-out site. Repeat distance compares clean seeds for the same prompt.
  Missing comparisons show a dash. Higher distance can also mean noise. Look at the screenshots.
- Before picking a checkpoint, score at least 20 blind comparisons across styles. Compare matched
  clean rates and requirement coverage. Prioritize designs with a recognizable subject-specific
  idea, legibility on mobile and controls that do what their labels promise. Inspect the closest
  training examples and repeated layouts before choosing a winner.
