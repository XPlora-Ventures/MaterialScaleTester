import csv
import datetime as dt
import io
import queue

from flask import Blueprint, request, jsonify, Response, stream_with_context

from db import MstStore
from device_manager import DeviceManager
from plug import PlugController

# Commands worth keeping in the event log (manual output toggles included,
# since they explain otherwise odd-looking telemetry).
_LOGGED_CMDS = {
    "start", "stop", "pause", "resume", "reset_count", "set_count", "set_phase_config",
    "set_humidity", "set_drier", "set_pump", "reset_thermal_fault",
}


def _parse_range():
    """?from=&to= as unix seconds, or ?hours=N back from now. Defaults to 6 h."""
    now = dt.datetime.now(dt.timezone.utc)
    if "from" in request.args:
        frm = dt.datetime.fromtimestamp(float(request.args["from"]), dt.timezone.utc)
        to = (dt.datetime.fromtimestamp(float(request.args["to"]), dt.timezone.utc)
              if "to" in request.args else now)
    else:
        hours = float(request.args.get("hours", 6))
        frm, to = now - dt.timedelta(hours=hours), now
    return frm, to


def _run_range(store: MstStore, run_id: int):
    r = store.run(run_id)
    if not r:
        return None
    end = r["ended_at"] or dt.datetime.now(dt.timezone.utc)
    return r["started_at"], end + dt.timedelta(seconds=1)


def create_blueprint(device_mgr: DeviceManager, store: MstStore, plug: PlugController,
                     set_plug_state, counter) -> Blueprint:
    bp = Blueprint("api", __name__)

    @bp.route("/api/status")
    def api_status():
        return jsonify({
            "device_connected": device_mgr.connected,
            "telemetry": device_mgr.last_telemetry,
            "db": store.enabled,
        })

    @bp.route("/api/command", methods=["POST"])
    def api_command():
        if not device_mgr.connected:
            return jsonify({"ok": False, "error": "device not connected"}), 503
        body = dict(request.json or {})
        cmd = body.get("cmd")
        if cmd == "stop":
            store.note_end_reason("stopped")
        if cmd in _LOGGED_CMDS:
            store.record_event("cmd_" + cmd, {k: v for k, v in body.items() if k != "cmd"} or None)

        if cmd == "set_count":
            val = body.get("val")
            if not isinstance(val, int) or val < 0:
                return jsonify({"ok": False, "error": "count must be a whole number ≥ 0"}), 400
            if counter.device_can_set_count:
                counter.set(0)                    # board stores the real value from now on
                device_mgr.send(body)
            else:
                if counter.raw_cycles is None:
                    return jsonify({"ok": False, "error": "no telemetry from the ESP32 yet"}), 503
                counter.set(val - counter.raw_cycles)   # older firmware: keep an offset on the server
            return jsonify({"ok": True})

        if cmd == "reset_count":
            counter.set(0)

        if cmd == "start" and body.get("target_cycles"):
            dev_target = counter.device_target(int(body["target_cycles"]))
            already_done = counter.raw_cycles if counter.raw_cycles is not None else 0
            if dev_target <= already_done:
                return jsonify({"ok": False, "error": "target is already reached — raise it or use 0 for no limit"}), 400
            body["target_cycles"] = dev_target

        device_mgr.send(body)
        return jsonify({"ok": True})

    # ── History (database) ───────────────────────────────────────────────────

    def _db_required():
        if not store.enabled:
            return jsonify({"error": "database not configured (SUPABASE_URL / SUPABASE_KEY)"}), 503
        return None

    @bp.route("/api/history")
    def api_history():
        if (err := _db_required()):
            return err
        run_id = request.args.get("run", type=int)
        if run_id:
            rng = _run_range(store, run_id)
            if not rng:
                return jsonify({"error": "run not found"}), 404
            frm, to = rng
        else:
            frm, to = _parse_range()
        s = store.series(frm, to, run_id, max_points=request.args.get("points", 900, type=int))
        return jsonify({
            "from": frm.timestamp(), "to": to.timestamp(),
            "step": s["step"], "points": s["points"],
            "events": store.events(frm, to, run_id),
        })

    @bp.route("/api/runs")
    def api_runs():
        if (err := _db_required()):
            return err
        return jsonify(store.runs())

    @bp.route("/api/runs/<int:run_id>/cycles")
    def api_run_cycles(run_id):
        if (err := _db_required()):
            return err
        return jsonify(store.cycle_stats(run_id))

    @bp.route("/api/runs/<int:run_id>/notes", methods=["POST"])
    def api_run_notes(run_id):
        if (err := _db_required()):
            return err
        store.set_run_notes(run_id, (request.json or {}).get("notes", "")[:2000])
        return jsonify({"ok": True})

    @bp.route("/api/history/export")
    def api_history_export():
        if (err := _db_required()):
            return err
        run_id = request.args.get("run", type=int)
        if run_id:
            rng = _run_range(store, run_id)
            if not rng:
                return jsonify({"error": "run not found"}), 404
            frm, to = rng
            fname = f"mst_run{run_id}.csv"
        else:
            frm, to = _parse_range()
            fname = f"mst_{frm:%Y%m%d_%H%M}_{to:%Y%m%d_%H%M}.csv"

        header = ["timestamp_utc", "run_id", "state", "temp_c", "temp_min", "temp_max",
                  "rtd_fault", "thermal", "humid", "drier", "pump", "hot_plate",
                  "cycles", "time_left_ms", "resolution"]

        @stream_with_context
        def generate():
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(header)
            for row in store.export_rows(frm, to, run_id):
                w.writerow(["" if v is None else int(v) if isinstance(v, bool) else v for v in row])
                if buf.tell() > 64_000:
                    yield buf.getvalue()
                    buf.seek(0); buf.truncate()
            yield buf.getvalue()

        return Response(generate(), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    # ── Wall plug ────────────────────────────────────────────────────────────

    @bp.route("/api/plug/on", methods=["POST"])
    def api_plug_on():
        try:
            plug.turn_on()
            set_plug_state(True)
            store.record_event("plug_manual", {"on": True})
            return jsonify({"ok": True, "state": True})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)})

    @bp.route("/api/plug/off", methods=["POST"])
    def api_plug_off():
        try:
            plug.turn_off()
            set_plug_state(False)
            store.record_event("plug_manual", {"on": False})
            return jsonify({"ok": True, "state": False})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)})

    @bp.route("/api/plug/status")
    def api_plug_status():
        on = plug.is_on()
        set_plug_state(on)
        return jsonify({"on": on})

    @bp.route("/api/plug/debug")
    def api_plug_debug():
        try:
            result = plug.list_devices()
            return jsonify({"ok": True, "devices": result})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)})

    # ── SD card passthrough ──────────────────────────────────────────────────

    @bp.route("/api/sd/files")
    def api_sd_files():
        q = device_mgr.start_sd_transfer()
        if q is None:
            return jsonify({"error": "SD transfer already in progress"}), 503
        try:
            device_mgr.send({"cmd": "list_files"})
            msg = q.get(timeout=8)
            if "error" in msg:
                return jsonify({"error": msg["error"]}), 502
            return jsonify(msg.get("files", []))
        except queue.Empty:
            return jsonify({"error": "device timeout"}), 504
        finally:
            device_mgr.end_sd_transfer()

    @bp.route("/api/sd/download/<path:filename>")
    def api_sd_download(filename):
        q = device_mgr.start_sd_transfer()
        if q is None:
            return jsonify({"error": "SD transfer already in progress"}), 503
        device_mgr.send({"cmd": "read_file", "name": "/" + filename})

        @stream_with_context
        def generate():
            try:
                while True:
                    try:
                        chunk = q.get(timeout=10)
                        if "error" in chunk:
                            break
                        yield chunk.get("data", "")
                        if chunk.get("done"):
                            break
                    except queue.Empty:
                        break
            finally:
                device_mgr.end_sd_transfer()

        return Response(
            generate(),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return bp
