-- Material Scale Tester — one-time setup for the shared Supabase project
-- (Regen Reactor project, ref cebjcwfbvwedbizngiqf).
--
-- Run this once in Supabase → SQL Editor. Safe to re-run.
-- Everything is prefixed mst_ so it never collides with Regen Reactor tables.
-- The dashboard talks to these through the REST API with the anon key
-- (SUPABASE_URL / SUPABASE_KEY), same as the Regen Reactor dashboard.

-- ── Tables ──────────────────────────────────────────────────────────────────

-- One row per test run: opens when the cycle engine leaves IDLE, closes when it returns.
create table if not exists public.mst_runs (
  id             bigint generated always as identity primary key,
  started_at     timestamptz not null default now(),
  ended_at       timestamptz,
  end_reason     text,
  humid_ms       integer,
  regen_ms       integer,
  cooldown_ms    integer,
  target_cycles  integer,
  start_cycles   integer not null default 0,
  end_cycles     integer,
  notes          text
);
create unique index if not exists mst_runs_single_open on public.mst_runs ((true)) where ended_at is null;
create index if not exists mst_runs_started_at on public.mst_runs (started_at desc);

-- Raw telemetry: every 10 s, or immediately on any state change. Kept 30 days.
create table if not exists public.mst_telemetry (
  ts            timestamptz not null default now(),
  run_id        bigint references public.mst_runs(id) on delete set null,
  state         text not null,
  temp_c        real,
  rtd_fault     boolean,
  thermal       text,
  humid         boolean,
  drier         boolean,
  pump          boolean,
  hot_plate     boolean,
  cycles        integer,
  time_left_ms  integer
);
create index if not exists mst_telemetry_ts     on public.mst_telemetry (ts);
create index if not exists mst_telemetry_run_ts on public.mst_telemetry (run_id, ts);

-- 1-minute rollups of raw rows older than 30 days. Kept forever.
create table if not exists public.mst_telemetry_1min (
  bucket     timestamptz primary key,
  run_id     bigint references public.mst_runs(id) on delete set null,
  state      text,
  temp_avg   real,
  temp_min   real,
  temp_max   real,
  rtd_fault  boolean,
  thermal    text,
  humid      boolean,
  drier      boolean,
  pump       boolean,
  hot_plate  boolean,
  cycles     integer
);
create index if not exists mst_telemetry_1min_run on public.mst_telemetry_1min (run_id, bucket);

-- Commands, thermal faults, connect/disconnect, ESP32 reboots, cycle completions.
create table if not exists public.mst_events (
  id      bigint generated always as identity primary key,
  ts      timestamptz not null default now(),
  run_id  bigint references public.mst_runs(id) on delete set null,
  kind    text not null,
  detail  jsonb
);
create index if not exists mst_events_ts  on public.mst_events (ts);
create index if not exists mst_events_run on public.mst_events (run_id, ts);

-- ── Access (anon key: read + insert; runs also updatable; no deletes) ──────

alter table public.mst_runs           enable row level security;
alter table public.mst_telemetry      enable row level security;
alter table public.mst_telemetry_1min enable row level security;
alter table public.mst_events         enable row level security;

drop policy if exists "mst_runs read"     on public.mst_runs;
drop policy if exists "mst_runs insert"   on public.mst_runs;
drop policy if exists "mst_runs update"   on public.mst_runs;
drop policy if exists "mst_tel read"      on public.mst_telemetry;
drop policy if exists "mst_tel insert"    on public.mst_telemetry;
drop policy if exists "mst_tel1m read"    on public.mst_telemetry_1min;
drop policy if exists "mst_events read"   on public.mst_events;
drop policy if exists "mst_events insert" on public.mst_events;

create policy "mst_runs read"     on public.mst_runs           for select to anon, authenticated using (true);
create policy "mst_runs insert"   on public.mst_runs           for insert to anon, authenticated with check (true);
create policy "mst_runs update"   on public.mst_runs           for update to anon, authenticated using (true) with check (true);
create policy "mst_tel read"      on public.mst_telemetry      for select to anon, authenticated using (true);
create policy "mst_tel insert"    on public.mst_telemetry      for insert to anon, authenticated with check (true);
create policy "mst_tel1m read"    on public.mst_telemetry_1min for select to anon, authenticated using (true);
create policy "mst_events read"   on public.mst_events         for select to anon, authenticated using (true);
create policy "mst_events insert" on public.mst_events         for insert to anon, authenticated with check (true);

-- ── Query functions (called via /rest/v1/rpc/...) ───────────────────────────

-- Chart series: raw + rollup rows re-bucketed to p_step_s seconds.
create or replace function public.mst_series(
  p_from timestamptz, p_to timestamptz, p_step_s integer, p_run bigint default null)
returns table (t bigint, temp real, tmin real, tmax real, state text,
               humid boolean, drier boolean, pump boolean, hot_plate boolean, cycles integer)
language sql stable
set search_path = ''
as $$
  with src as (
    select ts, state, temp_c as t_avg, temp_c as t_min, temp_c as t_max,
           rtd_fault, humid, drier, pump, hot_plate, cycles
      from public.mst_telemetry
     where ts >= p_from and ts < p_to and (p_run is null or run_id = p_run)
    union all
    select bucket, state, temp_avg, temp_min, temp_max,
           rtd_fault, humid, drier, pump, hot_plate, cycles
      from public.mst_telemetry_1min
     where bucket >= p_from and bucket < p_to and (p_run is null or run_id = p_run)
  )
  select extract(epoch from date_bin(make_interval(secs => p_step_s), ts, timestamptz '2000-01-01'))::bigint,
         (avg(t_avg) filter (where not coalesce(rtd_fault, false)))::real,
         min(t_min)  filter (where not coalesce(rtd_fault, false)),
         max(t_max)  filter (where not coalesce(rtd_fault, false)),
         (array_agg(state order by ts desc))[1],
         bool_or(humid), bool_or(drier), bool_or(pump), bool_or(hot_plate),
         max(cycles)
    from src
   group by 1
   order by 1
$$;

-- Per-cycle stats for a run. `cycles` = completed count, so rows with cycles=N are cycle N+1.
create or replace function public.mst_cycle_stats(p_run bigint)
returns table (cycle integer, started double precision, last_seen double precision,
               regen_peak real, regen_avg real, cooldown_min real, peak real, had_pause boolean)
language sql stable
set search_path = ''
as $$
  with src as (
    select ts, state, temp_c as t_avg, temp_c as t_max, temp_c as t_min, cycles, rtd_fault
      from public.mst_telemetry where run_id = p_run
    union all
    select bucket, state, temp_avg, temp_max, temp_min, cycles, rtd_fault
      from public.mst_telemetry_1min where run_id = p_run
  )
  select cycles + 1,
         extract(epoch from min(ts))::double precision,
         extract(epoch from max(ts))::double precision,
         max(t_max) filter (where state = 'regen'    and not coalesce(rtd_fault, false)),
         (avg(t_avg) filter (where state = 'regen'   and not coalesce(rtd_fault, false)))::real,
         min(t_min) filter (where state = 'cooldown' and not coalesce(rtd_fault, false)),
         max(t_max) filter (where not coalesce(rtd_fault, false)),
         count(*) filter (where state = 'paused') > 0
    from src where cycles is not null
   group by cycles order by cycles
$$;

-- CSV export rows (raw + rollups), paged by the caller with limit/offset.
create or replace function public.mst_export(
  p_from timestamptz, p_to timestamptz, p_run bigint default null)
returns table (ts timestamptz, run_id bigint, state text, temp_c real, temp_min real, temp_max real,
               rtd_fault boolean, thermal text, humid boolean, drier boolean, pump boolean,
               hot_plate boolean, cycles integer, time_left_ms integer, resolution text)
language sql stable
set search_path = ''
as $$
  select ts, run_id, state, temp_c, null::real, null::real, rtd_fault, thermal,
         humid, drier, pump, hot_plate, cycles, time_left_ms, 'raw'
    from public.mst_telemetry
   where ts >= p_from and ts < p_to and (p_run is null or run_id = p_run)
  union all
  select bucket, run_id, state, temp_avg, temp_min, temp_max, rtd_fault, thermal,
         humid, drier, pump, hot_plate, cycles, null, '1min'
    from public.mst_telemetry_1min
   where bucket >= p_from and bucket < p_to and (p_run is null or run_id = p_run)
  order by 1
$$;

-- Roll raw rows older than 30 days into 1-minute buckets, then delete them.
-- SECURITY DEFINER so the anon key can trigger it without delete rights.
create or replace function public.mst_downsample()
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into public.mst_telemetry_1min (
    bucket, run_id, state, temp_avg, temp_min, temp_max, rtd_fault, thermal,
    humid, drier, pump, hot_plate, cycles
  )
  select
    date_bin('1 minute', ts, timestamptz '2000-01-01') as b,
    (array_agg(run_id  order by ts desc))[1],
    (array_agg(state   order by ts desc))[1],
    avg(temp_c)::real, min(temp_c), max(temp_c),
    bool_or(rtd_fault),
    (array_agg(thermal order by ts desc))[1],
    bool_or(humid), bool_or(drier), bool_or(pump), bool_or(hot_plate),
    max(cycles)
  from public.mst_telemetry
  where ts < now() - interval '30 days'
  group by b
  on conflict (bucket) do nothing;

  delete from public.mst_telemetry where ts < now() - interval '30 days';
end;
$$;

revoke all on function public.mst_downsample() from public;
grant execute on function public.mst_series(timestamptz, timestamptz, integer, bigint) to anon, authenticated;
grant execute on function public.mst_cycle_stats(bigint)                             to anon, authenticated;
grant execute on function public.mst_export(timestamptz, timestamptz, bigint)        to anon, authenticated;
grant execute on function public.mst_downsample()                                    to anon, authenticated;

-- make the new tables/functions visible to the REST API immediately
notify pgrst, 'reload schema';
