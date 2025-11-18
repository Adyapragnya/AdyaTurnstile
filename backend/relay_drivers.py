# relay_drivers.py
import os, time, json, requests
from typing import Tuple, Optional

# Optional deps (present if installed)
try:
    import RPi.GPIO as RPI_GPIO
except Exception:
    RPI_GPIO = None
try:
    import pigpio as PIGPIO
except Exception:
    PIGPIO = None
try:
    import paho.mqtt.client as mqtt
except Exception:
    mqtt = None

RELAY_TOGGLE_PATH = os.getenv("RELAY_TOGGLE_PATH", "/relay/Toggle")
HTTP_TIMEOUT = float(os.getenv("RELAY_HTTP_TIMEOUT", "3.5"))
MQTT_URL = os.getenv("MQTT_URL", "")  # e.g. mqtt://user:pass@broker:1883
MQTT_PREFIX = os.getenv("MQTT_PREFIX", "turnstiles")
MQTT_QOS = int(os.getenv("MQTT_QOS", "1"))


LIVE_URL  = os.getenv("LIVE_URL", "").rstrip("/")
LOCAL_URL = os.getenv("LOCAL_URL", "").rstrip("/")

def resolve_env_base(base: str) -> str:
    """
    Allow base like '@LIVE/relay' or 'env://LIVE/relay' or '@LOCAL/relay'.
    Falls back to given base if no token present.
    """
    s = (base or "").strip()
    if not s:
        return s
    if s.startswith("env://"):
        tag, rest = s.split("://",1)[1].split("/",1) if "/" in s.split("://",1)[1] else (s.split("://",1)[1],"")
    elif s.startswith("@"):
        tag, rest = s[1:].split("/",1) if "/" in s[1:] else (s[1:], "")
    else:
        return s
    root = LIVE_URL if tag.upper().startswith("LIVE") else LOCAL_URL
    return (root + ("/"+rest if rest else "")).rstrip("/")



def parse_scheme(url: str) -> Tuple[str, str]:
    if not url:
        return "", ""
    s = url.strip()
    if "://" in s:
        sch, rest = s.split("://", 1)
        return sch.lower(), rest
    return s.lower(), ""


def _http_candidates(base: str):
    base_http = base.rstrip("/")
    candidates = [
        RELAY_TOGGLE_PATH,
        RELAY_TOGGLE_PATH.lower(),
        "/relay/toggle",
        "/relay/Toggle",
        "/toggle",
    ]
    qvars = [
        {"gpioPin": None, "togglePeriod": None},
        {"pin": None, "period": None},
        {"gpio": None, "sec": None},
        {"pin": None, "time": None},
    ]
    return base_http, candidates, qvars


class DirectHTTPDriver:
    def toggle(
        self, base_url: str, pin: int, seconds: float, active_low: bool
    ) -> Tuple[bool, str]:
        base_http, paths, qvars = _http_candidates(base_url)
        body = {"gpioPin": pin, "togglePeriod": seconds, "activeLow": bool(active_low)}
        last_err = "no candidates"
        for path in paths:
            if not path.startswith("/"):
                path = "/" + path
            url = base_http + path
            try:
                r = requests.post(url, json=body, timeout=HTTP_TIMEOUT)
                if r.ok:
                    return True, ""
                if r.status_code in (404, 405):
                    r2 = requests.put(url, json=body, timeout=HTTP_TIMEOUT)
                    if r2.ok:
                        return True, ""
                    if r2.status_code in (404, 405):
                        for qp in qvars:
                            qp = dict(qp, **{"activeLow": bool(active_low)})
                            # fill pin/period keys that exist in this variant
                            for k in ("gpioPin", "pin", "gpio"):
                                if k in qp:
                                    qp[k] = pin
                            for k in ("togglePeriod", "period", "sec", "time"):
                                if k in qp:
                                    qp[k] = seconds
                            r3 = requests.get(url, params=qp, timeout=HTTP_TIMEOUT)
                            if r3.ok:
                                return True, ""
                        last_err = f"GET variants at {url} failed"
                    else:
                        last_err = f"PUT {url} -> HTTP {r2.status_code}"
                else:
                    last_err = f"POST {url} -> HTTP {r.status_code}"
            except Exception as ex:
                last_err = f"{url}: {ex}"
                continue
        return False, last_err


class LocalGPIODriver:
    def __init__(self, numbering="BCM"):
        self.numbering = numbering.upper()

    def toggle(
        self, _base, pin: int, seconds: float, active_low: bool
    ) -> Tuple[bool, str]:
        if RPI_GPIO is None:
            return False, "RPi.GPIO not available"
        try:
            mode = RPI_GPIO.BCM if self.numbering == "BCM" else RPI_GPIO.BOARD
            RPI_GPIO.setwarnings(False)
            RPI_GPIO.setmode(mode)
            init = RPI_GPIO.HIGH if active_low else RPI_GPIO.LOW
            RPI_GPIO.setup(pin, RPI_GPIO.OUT, initial=init)
            on, off = (
                (RPI_GPIO.LOW, RPI_GPIO.HIGH)
                if active_low
                else (RPI_GPIO.HIGH, RPI_GPIO.LOW)
            )
            RPI_GPIO.output(pin, on)
            time.sleep(max(0.05, float(seconds)))
            RPI_GPIO.output(pin, off)
            return True, ""
        except Exception as ex:
            return False, f"Local GPIO error: {ex}"


class PigpioDriver:
    def toggle(
        self, base_url: str, pin: int, seconds: float, active_low: bool
    ) -> Tuple[bool, str]:
        if PIGPIO is None:
            return False, "pigpio not installed"
        scheme, rest = parse_scheme(base_url)
        host, port = (
            (rest or "").split(":", 1) if ":" in (rest or "") else (rest, "8888")
        )
        try:
            port = int(port)
        except:
            port = 8888
        pi = PIGPIO.pi(host, port)
        if not pi.connected:
            return False, f"pigpio cannot connect {host}:{port}"
        try:
            pi.set_mode(pin, PIGPIO.OUTPUT)
            on, off = (0, 1) if active_low else (1, 0)
            pi.write(pin, on)
            time.sleep(max(0.05, float(seconds)))
            pi.write(pin, off)
            return True, ""
        except Exception as ex:
            return False, f"pigpio error: {ex}"
        finally:
            try:
                pi.stop()
            except:
                pass


def _mk_mqtt_client():
    if mqtt is None:
        return None, "paho-mqtt not installed"
    if not MQTT_URL:
        return None, "MQTT_URL not set"
    # Parse scheme
    url = MQTT_URL
    scheme = "mqtt"
    if "://" in url:
        scheme, url = url.split("://", 1)
    use_tls = scheme in ("mqtts", "wss")
    use_ws  = scheme in ("ws", "wss")

    creds, hostport = (url.split("@",1) if "@" in url else ("", url))
    user, pwd = (creds.split(":",1) if ":" in creds else ("",""))
    host, port = (hostport.split(":",1) if ":" in hostport else (hostport, "1883"))
    try:
        port = int(port)
    except:
        port = 8883 if use_tls and not use_ws else (80 if use_ws and not use_tls else 1883)

    transport = "websockets" if use_ws else "tcp"
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                    client_id=f"frs-{int(time.time())}",
                    transport=transport)
    if user:
        c.username_pw_set(user, pwd)
    if use_tls:
        try:
            c.tls_set()  # system CAs
        except Exception:
            pass
    return (c, (host, port))

class MqttDriver:
    def toggle(
        self,
        base_url: str,
        pin: int,
        seconds: float,
        active_low: bool,
        device_id: str = None,
        device_name: str = None,
    ) -> Tuple[bool, str]:
        cli, hp = _mk_mqtt_client()
        if cli is None:
            return False, hp  # hp holds error string here
        host, port = hp if isinstance(hp, tuple) else ("", 1883)
        try:
            cli.connect(host, port, keepalive=15)
            topic = f"{MQTT_PREFIX}/pulse"
            payload = {
                "base_url": base_url or "",
                "pin": int(pin),
                "period": float(seconds),
                "active_low": bool(active_low),
                "device_id": device_id or "",
                "device_name": device_name or "",
            }
            cli.loop_start()
            info = cli.publish(topic, json.dumps(payload), qos=MQTT_QOS, retain=False)
            info.wait_for_publish(3.0)
            cli.loop_stop()
            cli.disconnect()
            return True, ""
        except Exception as ex:
            return False, f"MQTT publish failed: {ex}"


def choose_driver(base_url: str):
    scheme, _ = parse_scheme(base_url)
    if scheme in ("", "http", "https"):
        return DirectHTTPDriver()
    if scheme in ("gpio", "local"):
        return LocalGPIODriver(os.getenv("RELAY_GPIO_NUMBERING", "BCM"))
    if scheme == "pigpio":
        return PigpioDriver()
    if scheme == "mqtt":
        return MqttDriver()
    # default: try HTTP
    return DirectHTTPDriver()
