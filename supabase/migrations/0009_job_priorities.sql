-- Production Phase 3: job priorities. A button the user clicked (10) runs before a capture (5)
-- before background work (0: automatic re-clusters, re-analysis of fallback-tagged references).
-- `failed` stays the dead-letter state: all attempts used, never claimed again until retried.

alter table public.jobs add column if not exists priority smallint not null default 5;

drop index if exists public.jobs_pending_idx;
create index jobs_claim_idx on public.jobs (status, priority desc, created_at) where status in ('pending', 'running');

create or replace function public.claim_jobs(n integer)
returns setof public.jobs
language sql
security definer
set search_path = public
as $$
  update public.jobs
     set status = 'failed', error = 'The job stopped the worker too many times', updated_at = now()
   where status = 'running' and updated_at < now() - interval '10 minutes' and attempts >= 5;

  update public.jobs j
     set status = 'running', attempts = j.attempts + 1, updated_at = now()
   where j.id in (
     select id from public.jobs
      where (status = 'pending' and run_after <= now())
         or (status = 'running' and updated_at < now() - interval '10 minutes') -- crashed runner
      order by priority desc, created_at
      limit n
      for update skip locked
   )
  returning j.*;
$$;
revoke all on function public.claim_jobs(integer) from public, anon, authenticated;
