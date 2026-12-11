"""Material Scale Tester Dashboard — entry point."""

__version__ = "2.0.0"

import eventlet
eventlet.monkey_patch()

import os

from flask import Flask, render_template, session, redirect, url_for, request, jsonify
from flask_socketio import SocketIO
from flask_sock import Sock

from count_offset import CountOffset
from db import MstStore
from device_manager import DeviceManager
from plug import PlugController
from routes import create_blueprint

app = Flask(__name__, template_folder="templates")
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev")
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25}
socketio = SocketIO(app, cors_allowed_origins="*")
sock = Sock(app)

_LOGIN_USER = os.environ.get("DASHBOARD_USER", "admin")
_LOGIN_PASS = os.environ.get("DASHBOARD_PASS", "changeme")

_PUBLIC_PATHS = {"/login", "/ws/device"}

@app.before_request
def require_login():
    if request.path in _PUBLIC_PATHS or request.path.startswith("/socket.io"):
        return
    if not session.get("authed"):
        if request.path.startswith("/api/"):
            # JSON so the page can show a message instead of failing to parse the login HTML
            return jsonify({"error": "Session expired — reload the page to sign in"}), 401
        return redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if (request.form.get("username") == _LOGIN_USER and
                request.form.get("password") == _LOGIN_PASS):
            session["authed"] = True
            return redirect(url_for("index"))
        error = "Invalid username or password."
    return render_template("login.html", error=error)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

device_mgr = DeviceManager()
store      = MstStore()
counter    = CountOffset(store)
plug_ctrl  = PlugController()
device_mgr.set_transform(counter.adjust)

# Last known hot-plate (smart plug) state; the plug is driven by the server,
# so the ESP32 telemetry doesn't carry it.
_plug_state = {"on": None}

def set_plug_state(on: bool):
    _plug_state["on"] = on

def _on_telemetry(data: dict):
    msg_type = data.get("type")

    if msg_type == "set_plug":
        try:
            if data.get("val"):
                plug_ctrl.turn_on()
            else:
                plug_ctrl.turn_off()
            set_plug_state(bool(data.get("val")))
            socketio.emit("plug_state", {"on": bool(data.get("val"))})
        except Exception as e:
            print(f"[PLUG] set_plug from device error: {e}")
            store.record_event("plug_error", {"error": str(e), "requested": bool(data.get("val"))})
        return

    if msg_type in ("thermal_fault", "thermal_cleared", "thermal_alert"):
        if msg_type == "thermal_fault":
            store.note_end_reason("thermal_fault")
        store.record_event(msg_type, {"temp_c": data.get("temp_c"), "msg": data.get("msg")})
        socketio.emit("thermal_event", data)
        return

    if msg_type == "boot":
        store.record_event("device_boot", data)
        socketio.emit("device_boot", data)
        return

    if msg_type is not None:
        return

    socketio.emit("telemetry", data)
    store.record_telemetry(data, _plug_state["on"])

device_mgr.add_listener(_on_telemetry)

# ── ESP32 WebSocket endpoint ──────────────────────────────────────────────────

@sock.route("/ws/device")
def device_ws(ws):
    device_mgr.attach(ws)
    store.record_event("device_connected")
    socketio.emit("device_connected", True)
    try:
        while True:
            msg = ws.receive()
            if msg is None:
                break
            device_mgr.on_message(msg)
    finally:
        device_mgr.detach()
        store.record_event("device_disconnected")
        socketio.emit("device_connected", False)

# ── Routes ────────────────────────────────────────────────────────────────────

app.register_blueprint(create_blueprint(device_mgr, store, plug_ctrl, set_plug_state, counter))

@app.route("/")
def index():
    return render_template("index.html")

# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    socketio.run(app, host="0.0.0.0", port=port, debug=False, allow_unsafe_werkzeug=True)
