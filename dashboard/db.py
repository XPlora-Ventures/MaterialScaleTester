"""Supabase persistence for MST telemetry, runs and events.

Talks to the shared Supabase project (the Regen Reactor one) through its REST
API using SUPABASE_URL + SUPABASE_KEY (anon key), same as the Regen Reactor
dashboard. Tables are prefixed mst_ and created once by supabase/mst_setup.sql.
Disabled (all methods no-ops) when the env vars are missing.

Write policy: telemetry arrives every 2 s; a row is stored every 10 s, or
immediately when anything other than temperature / time-left changes.
Raw rows are kept 30 days, then rolled up into 1-minute buckets (kept forever)
by the mst_downsample() function, which this app calls every 6 hours.
"""

import datetime as dt
import os
import time

import eventlet
import requests
from eventlet.queue import Queue

WRITE_INTERVAL_S = 10
PAGE = 1000          # Supabase REST returns at most 1000 rows per request


def _iso(t: float | dt.datetime) -> str:
    if isinstance(t, dt.datetime):
        return t.isoformat()
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()


def _parse_ts(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s) if s else None


def _active(state: str) -> bool:
    return state in ("humid", "regen", "cooldown", "paused")


class SupabaseError(RuntimeError):
    pass


class _Rest:
    def __init__(self, url: str, key: str):
        self.base = url.strip().strip('"').rstrip("/") + "/rest/v1"
        key = key.strip().strip('"')
        self.s = requests.Session()
        self.s.headers.update({
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        })

    def _check(self, r):
        if r.status_code >= 300:
            raise SupabaseError(f"{r.request.method} {r.url.split('?')[0]} → {r.status_code}: {r.text[:300]}")
        return r

    def insert(self, table, row, returning=False):
        r = self._check(self.s.post(f"{self.base}/{table}", json=row, timeout=10,
                                    headers={"Prefer": "return=representation" if returning else "return=minimal"}))
        return r.json()[0] if returning else None

    def update(self, table, filters: dict, data: dict):
        self._check(self.s.patch(f"{self.base}/{table}", params=filters, json=data, timeout=10,
                                 headers={"Prefer": "return=minimal"}))

    def select(self, table, params: dict):
        return self._check(self.s.get(f"{self.base}/{table}", params=params, timeout=15)).json()

    def rpc(self, fn, args: dict, params: dict | None = None):
        r = self._check(self.s.post(f"{self.base}/rpc/{fn}", json=args, params=params or {}, timeout=30))
        return r.json() if r.content else None


class MstStore:
    def __init__(self):
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_KEY")
        self.enabled = bool(url and key)
        self._q: Queue = Queue()

        # write-side state (touched only by the writer greenthread)
        self._run_id: int | None = None
        self._run_settings: tuple | None = None
        self._last_written: dict | None = None
        self._last_write_t = 0.0
        self._pending_end_reason: str | None = None

        if not self.enabled:
            print("[DB] disabled (SUPABASE_URL / SUPABASE_KEY not set)")
            return

        self.api = _Rest(url, key)
        try:
            rows = self.api.select("mst_runs", {"select": "id", "ended_at": "is.null", "limit": 1})
            self._run_id = rows[0]["id"] if rows else None
            print(f"[DB] ready (open run: {self._run_id})")
        except Exception as e:
            print(f"[DB] init failed, disabling — has supabase/mst_setup.sql been run? {e}")
            self.enabled = False
            return

        eventlet.spawn(self._writer)
        eventlet.spawn(self._maintenance)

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

    def shift_open_run_start(self, delta: int):
        """Count was corrected mid-run: shift the open run's start count to match."""
        if self.enabled:
            self._q.put(("shift_start", delta, None, time.time()))

    def latest_event(self, kind: str):
        rows = self.api.select("mst_events", {"select": "ts,detail", "kind": f"eq.{kind}",
                                              "order": "id.desc", "limit": 1})
        return rows[0] if rows else None

    # ── writer greenthread ───────────────────────────────────────────────────

    def _writer(self):
        while True:
            kind, a, b, t = self._q.get()
            try:
                if kind == "telemetry":
                    self._handle_telemetry(a, b, t)
                elif kind == "event":
                    self._insert_event(a, b, t)
                elif kind == "end_reason":
                    self._pending_end_reason = a
                elif kind == "shift_start" and self._run_id is not None:
                    rows = self.api.select("mst_runs", {"select": "start_cycles", "id": f"eq.{self._run_id}"})
                    if rows:
                        self.api.update("mst_runs", {"id": f"eq.{self._run_id}"},
                                        {"start_cycles": rows[0]["start_cycles"] + a})
                    # don't let the jump look like completed cycles
                    if self._last_written and self._last_written.get("cycles") is not None:
                        self._last_written["cycles"] += a
            except Exception as e:
                print(f"[DB] write error: {e}")
                eventlet.sleep(1)

    def _insert_event(self, kind, detail, t):
        self.api.insert("mst_events", {"ts": _iso(t), "run_id": self._run_id,
                                       "kind": kind, "detail": detail})

    def _handle_telemetry(self, d: dict, hot_plate, t: float):
        state = d.get("state", "idle")
        cycles = d.get("cycles")
        settings = (d.get("humid_ms"), d.get("regen_ms"), d.get("cooldown_ms"), d.get("target"))

        # log cycle completions first, so the final cycle is attributed to the
        # run that is about to close
        prev = self._last_written
        # exactly +1 only: a bigger jump is an operator correction, not a completed cycle
        if prev and cycles is not None and prev.get("cycles") is not None and cycles == prev["cycles"] + 1:
            self._insert_event("cycle_complete", {"cycle": cycles}, t)

        # ── run bookkeeping ──
        if _active(state) and self._run_id is None:
            row = self.api.insert("mst_runs", {
                "started_at": _iso(t), "humid_ms": settings[0], "regen_ms": settings[1],
                "cooldown_ms": settings[2], "target_cycles": settings[3], "start_cycles": cycles or 0,
            }, returning=True)
            self._run_id = row["id"]
            self._run_settings = (settings, cycles)
            self._pending_end_reason = None
            self._insert_event("run_start", {"run_id": self._run_id, "cycles": cycles}, t)
        elif not _active(state) and self._run_id is not None:
            reason = self._pending_end_reason
            if reason is None:
                tgt = d.get("target") or 0
                reason = "target_reached" if tgt and (cycles or 0) >= tgt else "stopped"
            self.api.update("mst_runs", {"id": f"eq.{self._run_id}"},
                            {"ended_at": _iso(t), "end_cycles": cycles, "end_reason": reason})
            self._insert_event("run_end", {"run_id": self._run_id, "reason": reason, "cycles": cycles}, t)
            self._run_id = None
            self._run_settings = None
            self._pending_end_reason = None
        elif self._run_id is not None and self._run_settings != (settings, cycles):
            # keep run settings / running count current (durations may change on resume)
            self.api.update("mst_runs", {"id": f"eq.{self._run_id}"}, {
                "humid_ms": settings[0], "regen_ms": settings[1], "cooldown_ms": settings[2],
                "target_cycles": settings[3], "end_cycles": cycles,
            })
            self._run_settings = (settings, cycles)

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

        self.api.insert("mst_telemetry", {
            **row, "ts": _iso(t), "run_id": self._run_id,
            "temp_c": d.get("temp_c"), "time_left_ms": d.get("time_left_ms"),
        })
        self._last_written = row
        self._last_write_t = t

    # ── maintenance greenthread ──────────────────────────────────────────────

    def _maintenance(self):
        eventlet.sleep(60)
        while True:
            try:
                self.api.rpc("mst_downsample", {})
            except Exception as e:
                print(f"[DB] downsample error: {e}")
            eventlet.sleep(6 * 3600)

    # ── read API ─────────────────────────────────────────────────────────────

    def series(self, frm: dt.datetime, to: dt.datetime, run_id: int | None = None,
               max_points: int = 900) -> dict:
        max_points = min(max_points, PAGE - 50)
        span = max((to - frm).total_seconds(), 1)
        step = max(10, int(span / max_points))
        for s in (10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 43200, 86400):
            if s >= step:
                step = s
                break
        rows = self.api.rpc("mst_series", {"p_from": _iso(frm), "p_to": _iso(to),
                                           "p_step_s": step, "p_run": run_id})
        return {"step": step, "points": rows}

    def events(self, frm, to, run_id=None):
        params = {"select": "ts,kind,detail,run_id",
                  "and": f"(ts.gte.{_iso(frm)},ts.lt.{_iso(to)})",
                  "order": "ts.desc,id.desc", "limit": PAGE}
        if run_id:
            params["run_id"] = f"eq.{run_id}"
        rows = self.api.select("mst_events", params)
        rows.reverse()
        for r in rows:
            r["t"] = _parse_ts(r.pop("ts")).timestamp()
        return rows

    def runs(self, limit=100):
        rows = self.api.select("mst_runs", {"select": "*", "order": "started_at.desc", "limit": limit})
        for r in rows:
            r["started"] = _parse_ts(r.pop("started_at")).timestamp()
            e = _parse_ts(r.pop("ended_at"))
            r["ended"] = e.timestamp() if e else None
        return rows

    def run(self, run_id):
        rows = self.api.select("mst_runs", {"select": "id,started_at,ended_at", "id": f"eq.{run_id}"})
        if not rows:
            return None
        r = rows[0]
        return {"id": r["id"], "started_at": _parse_ts(r["started_at"]), "ended_at": _parse_ts(r["ended_at"])}

    def set_run_notes(self, run_id, notes):
        self.api.update("mst_runs", {"id": f"eq.{run_id}"}, {"notes": notes})

    def cycle_stats(self, run_id):
        return self.api.rpc("mst_cycle_stats", {"p_run": run_id})

    EXPORT_COLS = ["ts", "run_id", "state", "temp_c", "temp_min", "temp_max", "rtd_fault",
                   "thermal", "humid", "drier", "pump", "hot_plate", "cycles", "time_left_ms",
                   "resolution"]

    def export_rows(self, frm, to, run_id=None):
        """Yields rows (lists in EXPORT_COLS order), paging through the REST API."""
        args = {"p_from": _iso(frm), "p_to": _iso(to), "p_run": run_id}
        offset = 0
        while True:
            page = self.api.rpc("mst_export", args, params={"limit": PAGE, "offset": offset})
            for r in page:
                yield [r[c] for c in self.EXPORT_COLS]
            if len(page) < PAGE:
                return
            offset += PAGE
