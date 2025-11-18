# edge_agent.py
import os, json, time, threading, requests
import paho.mqtt.client as mqtt

MQTT_URL    = os.getenv("MQTT_URL", "mqtts://adyapragnya:Adyapragnya2608@sailnext.adyapragnya.in:8883")
MQTT_PREFIX = os.getenv("MQTT_PREFIX", "turnstiles")
HTTP_TIMEOUT = float(os.getenv("EA_HTTP_TIMEOUT", "4"))
PRINT = lambda *a,**k: print("[edge]", *a, **k)

def _parse(url):
    scheme = "mqtt"
    u = url
    if "://" in u:
        scheme, u = u.split("://", 1)
    creds, hostport = (u.split("@",1) if "@" in u else ("",u))
    user, pwd = (creds.split(":",1) if ":" in creds else ("",""))
    host, port = (hostport.split(":",1) if ":" in hostport else (hostport,"1883"))
    return scheme, user, pwd, host, int(port)

scheme, user, pwd, host, port = _parse(MQTT_URL)
transport = "websockets" if scheme in ("ws","wss") else "tcp"
cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                  client_id=f"edge-{int(time.time())}",
                  transport=transport)
if user:
    cli.username_pw_set(user, pwd)
if scheme in ("mqtts","wss"):
    try: cli.tls_set()
    except Exception: pass

scheme, user, pwd, host, port = _parse(MQTT_URL)
transport = "websockets" if scheme in ("ws","wss") else "tcp"
cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"edge-{int(time.time())}", transport=transport)
if user: cli.username_pw_set(user, pwd)
if scheme in ("mqtts","wss"):
    try: cli.tls_set()
    except Exception: pass
    
def on_message(client, userdata, msg):
    try:
        js = json.loads(msg.payload.decode("utf-8","ignore"))
        base = (js.get("base_url") or "").rstrip("/")
        pin  = int(js.get("pin", 0))
        sec  = float(js.get("period", 1))
        active_low = bool(js.get("active_low", False))
        # Call local relay HTTP (the agent is inside the LAN, so 192.168.* is reachable)
        # POST, then PUT, then GET variants
        paths = ["/relay/Toggle","/relay/toggle","/toggle"]
        body = {"gpioPin": pin, "togglePeriod": sec, "activeLow": active_low}
        for p in paths:
            url = base + (p if p.startswith("/") else "/"+p)
            try:
                r = requests.post(url, json=body, timeout=HTTP_TIMEOUT)
                if r.ok: PRINT("pulse ok via", url); return
                if r.status_code in (404,405):
                    r2 = requests.put(url, json=body, timeout=HTTP_TIMEOUT)
                    if r2.ok: PRINT("pulse ok via", url, "(PUT)"); return
            except Exception as ex:
                last = ex
                continue
        PRINT("pulse FAILED for", base, "pin", pin)
    except Exception as ex:
        PRINT("bad message:", ex)

def main():
    cli.on_message = on_message
    cli.connect(host, port, keepalive=20)
    topic = f"{MQTT_PREFIX}/pulse"
    cli.subscribe(topic, qos=1)
    PRINT("listening on", topic, "via", host, port)
    cli.loop_forever()

if __name__ == "__main__":
    main()
