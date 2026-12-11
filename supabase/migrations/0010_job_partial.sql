-- Production Phase 4: design.md streaming. While a spec job runs, the worker writes the document
-- written so far to `partial` (every ~1.5 s while the model streams), and the design.md page
-- shows it. Cleared when the job finishes. Readable through the existing "own jobs: read" policy.

alter table public.jobs add column if not exists partial text;
