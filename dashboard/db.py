"""Postgres persistence for MST telemetry, runs and events.

Everything lives in the `mst` schema so it can share a database with other
projects. Tables are created on startup if missing. Enabled only when
DATABASE_URL is set; otherwise every method is a no-op.

Write policy: telemetry arrives every 2 s; a row is stored every 10 s, or
immediately when anything other than temperature / time-left changes.
Raw rows are kept 30 days, then rolled up into 1-minute buckets (kept forever).
"""

import datetime as dt
import json
import os
import threading
import time

import eventlet
from eventlet.queue import Queue

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
    from psycogreen.eventlet import patch_psycopg
    patch_psycopg()
except ImportError:  # dashboard still runs without DB support
    psycopg2 = None

WRITE_INTERVAL_S = 10
RAW_RETENTION    = "30 days"

SCHEMA_SQL = """
create schema if not exists mst;

create table if not exists mst.runs (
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
create unique index if not exists runs_single_open on mst.runs ((true)) where ended_at is null;
create index if not exists runs_started_at on mst.runs (started_at desc);

create table if not exists mst.telemetry (
  ts            timestamptz not null default now(),
  run_id        bigint references mst.runs(id) on delete set null,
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
create index if not exists telemetry_ts     on mst.telemetry (ts);
create index if not exists telemetry_run_ts on mst.telemetry (run_id, ts);

create table if not exists mst.telemetry_1min (
  bucket     timestamptz primary key,
  run_id     bigint references mst.runs(id) on delete set null,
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
create index if not exists telemetry_1min_run on mst.telemetry_1min (run_id, bucket);

create table if not exists mst.events (
  id      bigint generated always as identity primary key,
  ts      timestamptz not null default now(),
  run_id  bigint references mst.runs(id) on delete set null,
  kind    text not null,
  detail  jsonb
);
create index if not exists events_ts  on mst.events (ts);
create index if not exists events_run on mst.events (run_id, ts);
"""

DOWNSAMPLE_SQL = f"""
insert into mst.telemetry_1min (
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
from mst.telemetry
where ts < now() - interval '{RAW_RETENTION}'
group by b
on conflict (bucket) do nothing;

delete from mst.telemetry where ts < now() - interval '{RAW_RETENTION}';
"""

# Raw rows and 1-minute rollups never overlap in time, so history queries
# union both and re-bucket to the requested resolution.
_SERIES_SQL = """
with src as (
  select ts, run_id, state, temp_c as t_avg, temp_c as t_min, temp_c as t_max,
         rtd_fault, thermal, humid, drier, pump, hot_plate, cycles
    from mst.telemetry
   where ts >= %(frm)s and ts < %(to)s {run_filter}
  union all
  select bucket, run_id, state, temp_avg, temp_min, temp_max,
         rtd_fault, thermal, humid, drier, pump, hot_plate, cycles
    from mst.telemetry_1min
   where bucket >= %(frm)s and bucket < %(to)s {run_filter}
)
select extract(epoch from date_bin(%(step)s::interval, ts, timestamptz '2000-01-01'))::bigint as t,
       avg(t_avg) filter (where not coalesce(rtd_fault, false))::real as temp,
       min(t_min) filter (where not coalesce(rtd_fault, false))       as tmin,
       max(t_max) filter (where not coalesce(rtd_fault, false))       as tmax,
       (array_agg(state order by ts desc))[1]                         as state,
       bool_or(humid) as humid, bool_or(drier) as drier,
       bool_or(pump)  as pump,  bool_or(hot_plate) as hot_plate,
       max(cycles) as cycles
  from src
 group by 1
 order by 1
"""


def _active(state: str) -> bool:
    return state in ("humid", "regen", "cooldown", "paused")


class MstStore:
    def __init__(self, dsn: str | None = None):
        self._dsn = dsn or os.environ.get("DATABASE_URL")
        self.enabled = bool(self._dsn) and psycopg2 is not None
        self._pool = None
        self._q: Queue = Queue()
        self._lock = threading.Lock()

        # write-side state (touched only by the writer greenthread)
        self._run_id: int | None = None
        self._last_written: dict | None = None
        self._last_write_t = 0.0
        self._pending_end_reason: str | None = None

        if not self.enabled:
            why = "DATABASE_URL not set" if not self._dsn else "psycopg2 not installed"
            print(f"[DB] disabled ({why})")
            return

        try:
            self._pool = ThreadedConnectionPool(1, 4, self._dsn)
            self._exec(SCHEMA_SQL)
            row = self._one("select id from mst.runs where ended_at is null")
            self._run_id = row[0] if row else None
            print(f"[DB] ready (open run: {self._run_id})")
        except Exception as e:
            print(f"[DB] init failed, disabling: {e}")
            self.enabled = False
            return

        eventlet.spawn(self._writer)
        eventlet.spawn(self._maintenance)

    # ── low-level helpers ────────────────────────────────────────────────────

    def _conn(self):
        return _PooledConn(self._pool)

    def _exec(self, sql, params=None):
        with self._conn() as c, c.cursor() as cur:
            cur.execute(sql, params)

    def _one(self, sql, params=None):
        with self._conn() as c, c.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()

    def _all(self, sql, params=None, dict_rows=True):
        with self._conn() as c:
            factory = psycopg2.extras.RealDictCursor if dict_rows else None
            with c.cursor(cursor_factory=factory) as cur:
                cur.execute(sql, params)
                return cur.fetchall()

    # ── public write API (non-blocking, queued) ──────────────────────────────

    def record_telemetry(self, data: dict, hot_plate: bool | None):
        if self.enabled:
            self._q.put(("telemetry", data, hot_plate, time.time()))

    def record_event(self, kind: str, detail: dict | None = None):
        if self.enabled:
            self._q.put(("event", kind, detail, time.time()))

    def note_end_reason(self, reason: str):
        """Hint for why the current run is about to end (stop cmd, thermal fault)."""
        if self.enabled:
            self._q.put(("end_reason", reason, None, time.time()))

    # ── writer greenthread ───────────────────────────────────────────────────

    def _writer(self):
        while True:
            item = self._q.get()
            try:
                kind, a, b, t = item
                if kind == "telemetry":
                    self._handle_telemetry(a, b, t)
                elif kind == "event":
                    self._insert_event(a, b, t)
                elif kind == "end_reason":
                    self._pending_end_reason = a
            except Exception as e:
                print(f"[DB] write error: {e}")
                eventlet.sleep(1)

    def _insert_event(self, kind, detail, t):
        self._exec(
            "insert into mst.events (ts, run_id, kind, detail) values (to_timestamp(%s), %s, %s, %s)",
            (t, self._run_id, kind, json.dumps(detail) if detail is not None else None),
        )

    def _handle_telemetry(self, d: dict, hot_plate, t: float):
        state = d.get("state", "idle")
        cycles = d.get("cycles")

        # log cycle completions first, so the final cycle is attributed to the
        # run that is about to close
        prev = self._last_written
        if prev and cycles is not None and prev.get("cycles") is not None and cycles > prev["cycles"]:
            self._insert_event("cycle_complete", {"cycle": cycles}, t)

        # ── run bookkeeping ──
        if _active(state) and self._run_id is None:
            row = self._one(
                """insert into mst.runs (started_at, humid_ms, regen_ms, cooldown_ms,
                                         target_cycles, start_cycles)
                   values (to_timestamp(%s), %s, %s, %s, %s, %s) returning id""",
                (t, d.get("humid_ms"), d.get("regen_ms"), d.get("cooldown_ms"),
                 d.get("target"), cycles or 0),
            )
            self._run_id = row[0]
            self._pending_end_reason = None
            self._insert_event("run_start", {"run_id": self._run_id, "cycles": cycles}, t)
        elif not _active(state) and self._run_id is not None:
            reason = self._pending_end_reason
            if reason is None:
                tgt = d.get("target") or 0
                reason = "target_reached" if tgt and (cycles or 0) >= tgt else "stopped"
            self._exec(
                """update mst.runs set ended_at = to_timestamp(%s), end_cycles = %s,
                                      end_reason = %s where id = %s""",
                (t, cycles, reason, self._run_id),
            )
            self._insert_event("run_end", {"run_id": self._run_id, "reason": reason, "cycles": cycles}, t)
            self._run_id = None
            self._pending_end_reason = None
        elif self._run_id is not None:
            # keep run settings current (durations may change on resume)
            self._exec(
                """update mst.runs set humid_ms = %s, regen_ms = %s, cooldown_ms = %s,
                                      target_cycles = %s, end_cycles = %s
                    where id = %s and (humid_ms, regen_ms, cooldown_ms, target_cycles, coalesce(end_cycles, -1))
                          is distinct from (%s, %s, %s, %s, %s)""",
                (d.get("humid_ms"), d.get("regen_ms"), d.get("cooldown_ms"), d.get("target"), cycles,
                 self._run_id,
                 d.get("humid_ms"), d.get("regen_ms"), d.get("cooldown_ms"), d.get("target"),
                 cycles if cycles is not None else -1),
            )

        row = {
            "state": state,
            "rtd_fault": bool(d.get("rtd_fault", False)),
            "thermal": d.get("thermal"),
            "humid": bool(d.get("solenoid_humid", False)),
            "drier": bool(d.get("solenoid_drier", False)),
            "pump": bool(d.get("solenoid_pump", False)),
            "hot_plate": hot_plate,
            "cycles": cycles,
        }

        changed = prev is None or prev != row
        if not changed and t - self._last_write_t < WRITE_INTERVAL_S:
            return

        temp = d.get("temp_c")
        self._exec(
            """insert into mst.telemetry (ts, run_id, state, temp_c, rtd_fault, thermal,
                                          humid, drier, pump, hot_plate, cycles, time_left_ms)
               values (to_timestamp(%s), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (t, self._run_id, state, temp, row["rtd_fault"], row["thermal"],
             row["humid"], row["drier"], row["pump"], hot_plate, cycles, d.get("time_left_ms")),
        )
        self._last_written = row
        self._last_write_t = t

    # ── maintenance greenthread ──────────────────────────────────────────────

    def _maintenance(self):
        eventlet.sleep(60)
        while True:
            try:
                self._exec(DOWNSAMPLE_SQL)
            except Exception as e:
                print(f"[DB] downsample error: {e}")
            eventlet.sleep(6 * 3600)

    # ── read API ─────────────────────────────────────────────────────────────

    def series(self, frm: dt.datetime, to: dt.datetime, run_id: int | None = None,
               max_points: int = 1500) -> dict:
        span = max((to - frm).total_seconds(), 1)
        step = max(10, int(span / max_points))
        # round to friendly steps
        for s in (10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 43200, 86400):
            if s >= step:
                step = s
                break
        run_filter = "and run_id = %(run)s" if run_id else ""
        rows = self._all(_SERIES_SQL.format(run_filter=run_filter),
                         {"frm": frm, "to": to, "step": f"{step} seconds", "run": run_id})
        return {"step": step, "points": rows}

    def events(self, frm, to, run_id=None):
        run_filter = "and run_id = %(run)s" if run_id else ""
        return self._all(
            f"""select extract(epoch from ts)::float as t, kind, detail, run_id
                  from mst.events where ts >= %(frm)s and ts < %(to)s {run_filter}
                 order by ts limit 2000""",
            {"frm": frm, "to": to, "run": run_id},
        )

    def runs(self, limit=100):
        return self._all(
            """select id, extract(epoch from started_at)::float as started,
                      extract(epoch from ended_at)::float as ended,
                      end_reason, humid_ms, regen_ms, cooldown_ms, target_cycles,
                      start_cycles, end_cycles, notes
                 from mst.runs order by started_at desc limit %s""",
            (limit,),
        )

    def run(self, run_id):
        rows = self._all(
            """select id, started_at, ended_at from mst.runs where id = %s""", (run_id,))
        return rows[0] if rows else None

    def set_run_notes(self, run_id, notes):
        self._exec("update mst.runs set notes = %s where id = %s", (notes, run_id))

    def cycle_stats(self, run_id):
        """Per-cycle stats. `cycles` is the count of completed cycles, so rows
        with cycles = N belong to cycle N+1."""
        return self._all(
            """with src as (
                 select ts, state, temp_c as t_avg, temp_c as t_max, temp_c as t_min, cycles, rtd_fault
                   from mst.telemetry where run_id = %(run)s
                 union all
                 select bucket, state, temp_avg, temp_max, temp_min, cycles, rtd_fault
                   from mst.telemetry_1min where run_id = %(run)s
               )
               select cycles + 1 as cycle,
                      extract(epoch from min(ts))::float as started,
                      extract(epoch from max(ts))::float as last_seen,
                      max(t_max) filter (where state = 'regen'    and not coalesce(rtd_fault,false)) as regen_peak,
                      avg(t_avg) filter (where state = 'regen'    and not coalesce(rtd_fault,false))::real as regen_avg,
                      min(t_min) filter (where state = 'cooldown' and not coalesce(rtd_fault,false)) as cooldown_min,
                      max(t_max) filter (where not coalesce(rtd_fault,false)) as peak,
                      count(*) filter (where state = 'paused') > 0 as had_pause
                 from src where cycles is not null
                group by cycles order by cycles""",
            {"run": run_id},
        )

    def export_rows(self, frm, to, run_id=None):
        """Yields raw rows (and 1-min rollups for older data) for CSV export."""
        run_filter = "and run_id = %(run)s" if run_id else ""
        sql = f"""
          select ts, run_id, state, temp_c, null::real as temp_min, null::real as temp_max,
                 rtd_fault, thermal, humid, drier, pump, hot_plate, cycles, time_left_ms, 'raw' as res
            from mst.telemetry where ts >= %(frm)s and ts < %(to)s {run_filter}
          union all
          select bucket, run_id, state, temp_avg, temp_min, temp_max,
                 rtd_fault, thermal, humid, drier, pump, hot_plate, cycles, null, '1min'
            from mst.telemetry_1min where bucket >= %(frm)s and bucket < %(to)s {run_filter}
          order by 1"""
        with self._conn() as c, c.cursor(name="mst_export") as cur:
            cur.itersize = 2000
            cur.execute(sql, {"frm": frm, "to": to, "run": run_id})
            for r in cur:
                yield r


class _PooledConn:
    """Context manager: borrow a pooled connection, commit/rollback, return it."""

    def __init__(self, pool):
        self._pool = pool
        self._c = None

    def __enter__(self):
        self._c = self._pool.getconn()
        return self._c

    def __exit__(self, exc_type, *_):
        try:
            if exc_type:
                try:
                    self._c.rollback()
                except Exception:
                    pass
            else:
                self._c.commit()
        finally:
            # drop broken connections instead of returning them
            self._pool.putconn(self._c, close=bool(self._c.closed))
        return False
