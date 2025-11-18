import os, time, threading
from flask import Flask, request, jsonify
from flask_cors import CORS

# --- GPIO (real on Pi, simulated elsewhere) ---
try:
    import RPi.GPIO as GPIO  # Only available on Raspberry Pi

    REAL_GPIO = True
except Exception:
    REAL_GPIO = False

    class _DummyGPIO:
        BCM = "BCM"
        OUT = "OUT"

        def setwarnings(self, *_):
            pass

        def setmode(self, *_):
            pass

        def setup(self, *_):
            pass

        def output(self, pin, val):
            print(f"[SIM] GPIO {pin} -> {'HIGH' if val else 'LOW'}")

        def cleanup(self):
            print("[SIM] cleanup()")

    GPIO = _DummyGPIO()  # type: ignore

# --- App ---
app = Flask(__name__)
CORS(app)

GPIO.setwarnings(False)
GPIO.setmode(GPIO.BCM)

# Keep track of pins we configured so we can reuse safely
_configured = set()
_cfg_lock = threading.Lock()


def _ensure_output(pin: int):
    with _cfg_lock:
        if pin not in _configured:
            GPIO.setup(pin, GPIO.OUT)
            _configured.add(pin)


def _pulse(pin: int, seconds: float, active_low: bool = False):
    """Drive pin for 'seconds' then release. active_low means LOW=on, HIGH=off."""
    _ensure_output(pin)
    on, off = (0, 1) if active_low else (1, 0)
    GPIO.output(pin, on)
    time.sleep(max(0.0, seconds))
    GPIO.output(pin, off)


def _parse_bool(val, default=False):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    return s in ("1", "true", "yes", "y", "on")


DEFAULT_ACTIVE_LOW = _parse_bool(os.getenv("DEFAULT_ACTIVE_LOW"), False)


@app.get("/health")
def health():
    return jsonify(ok=True, gpio="real" if REAL_GPIO else "simulated")


@app.route("/relay/Toggle", methods=["POST", "GET"])
def relay_toggle():
    # Accept both JSON body and query params
    js = {}
    if request.is_json:
        try:
            js = request.get_json(force=True, silent=True) or {}
        except Exception:
            js = {}
    # Prefer explicit JSON; fall back to query args
    pin = js.get("gpioPin", request.args.get("gpioPin", request.args.get("pin")))
    period = js.get(
        "togglePeriod",
        request.args.get(
            "togglePeriod",
            request.args.get(
                "period", request.args.get("sec", request.args.get("time", 1))
            ),
        ),
    )
    active_low = js.get("activeLow", request.args.get("activeLow", DEFAULT_ACTIVE_LOW))
    dry_run = js.get("dryRun", request.args.get("dryRun", False))

    try:
        pin = int(pin)
        period = float(period)
        active_low = _parse_bool(active_low, DEFAULT_ACTIVE_LOW)
        dry_run = _parse_bool(dry_run, False)
    except Exception:
        return (
            jsonify(
                ok=False,
                error="Bad parameters. Need gpioPin(int) and togglePeriod(float).",
            ),
            400,
        )

    if period < 0 or period > 10:
        return jsonify(ok=False, error="togglePeriod out of safe range (0..10s)"), 400

    if dry_run or not REAL_GPIO:
        # Simulate pulse without hardware (useful from Windows/Postman)
        msg = f"Simulated pulse: pin={pin}, seconds={period}, activeLow={active_low}"
        # Run async to match real behavior
        threading.Thread(
            target=lambda: _pulse(pin, 0 if dry_run else period, active_low),
            daemon=True,
        ).start()
        return jsonify(ok=True, simulated=not REAL_GPIO, message=msg)

    # Real GPIO pulse, run in a thread so request returns quickly
    t = threading.Thread(target=_pulse, args=(pin, period, active_low), daemon=True)
    t.start()
    return jsonify(ok=True, pin=pin, seconds=period, activeLow=active_low)


@app.get("/")
def index():
    return (
        "<h3>Relay API</h3>"
        '<p>POST /relay/Toggle  {"gpioPin":18,"togglePeriod":1}</p>'
        "<p>GET  /relay/Toggle?gpioPin=18&togglePeriod=1</p>"
        "<p>/health</p>"
    ), 200


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5000"))
    try:
        app.run(host=host, port=port)
    finally:
        GPIO.cleanup()
