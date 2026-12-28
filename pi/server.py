#!/usr/bin/env python3
"""pc-waker: small authenticated web page on the Pi that wakes the PC and shows its status.

Standard library only, so nothing needs a wheel on the Pi's 32-bit ARM.

    python3 server.py              run the web server
    python3 server.py setup        create pc-waker.env (secrets) and set the password
    python3 server.py set-password change the password (logs out every browser)
    python3 server.py agent-token  print the token the PC agent needs
    python3 server.py room-token   print (and create on first use) the room sensor's token
    python3 server.py find-pc      find the PC's current IP by MAC and ping it (exit 0 = on)
"""
import base64
import getpass
import hashlib
import hmac
import html
import ipaddress
import json
import math
import os
import secrets
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import wol
import locate
import notify
import autosleep
import vault_status
import room
from locate import Locator

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
ENV_FILE = Path(os.environ.get("PC_WAKER_ENV", HERE / "pc-waker.env"))

DEFAULTS = {
    "PC_MAC": "",                                # wired NIC: target of the magic packet
    "PC_MACS": "",                               # all PC NICs (wired, Wi-Fi): identify the PC
    "PC_IP": "",                                # optional first guess; the IP is found by MAC
    "SCAN_SUBNET": "192.168.3.0/24",
    "WOL_BROADCAST": "192.168.3.255",
    "WOL_SOURCE_IP": "192.168.3.4",
    "APOLLO_PORT": "47990",
    "BIND": "0.0.0.0",
    "PORT": "8765",
    "SESSION_DAYS": "30",
}

def _state_file() -> Path:
    # systemd sets STATE_DIRECTORY (/var/lib/pc-waker) from StateDirectory= in the unit.
    d = os.environ.get("STATE_DIRECTORY") or "/var/lib/pc-waker"
    return Path(d) / "state.json" if os.access(d, os.W_OK) else HERE / "state.json"


COOKIE = "pcw_session"
STATUS_TTL = 3          # seconds a probe result is reused, so several open tabs cost one probe
AGENT_STALE = 45        # heartbeat older than this = agent not reporting
WAKE_WINDOW = 180       # after a wake request, look for the PC's (possibly new) address more often
WAKE_COOLDOWN = 10      # seconds between accepted wake requests
LOGIN_WINDOW = 15 * 60  # failed logins are counted over this window...
LOGIN_MAX_FAILS = 5     # ...and this many from one address locks it out for the window


# ---------------------------------------------------------------- config

def read_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def write_env(path: Path, updates: dict) -> None:
    """Set keys in the env file, keeping comments and other keys. File is created 0600."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    todo = dict(updates)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in todo:
            lines[i] = f"{key}={todo.pop(key)}"
    lines += [f"{k}={v}" for k, v in todo.items()]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(read_env(ENV_FILE))
    missing = [k for k in ("PASSWORD_HASH", "SECRET_KEY", "AGENT_TOKEN") if not cfg.get(k)]
    if missing:
        sys.exit(f"{ENV_FILE}: missing {', '.join(missing)}. Run: python3 server.py setup")
    return cfg


# ---------------------------------------------------------------- passwords and sessions

def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2**14, 8, 1
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${n}${r}${p}${b64(salt)}${b64(dk)}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                             p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def _sign(cfg: dict, payload: str) -> str:
    # The password hash is part of the key, so changing the password logs out every browser.
    key = (cfg["SECRET_KEY"] + cfg["PASSWORD_HASH"]).encode()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def make_session(cfg: dict) -> str:
    exp = str(int(time.time()) + int(cfg["SESSION_DAYS"]) * 86400)
    return f"{exp}.{_sign(cfg, exp)}"


def valid_session(cfg: dict, value: str) -> bool:
    exp, _, sig = (value or "").partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    return hmac.compare_digest(sig, _sign(cfg, exp))


# ---------------------------------------------------------------- probes

def tcp_open(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=1):
            return True
    except OSError:
        return False


def clean_chat(chat):
    """Keep only a short, well-formed preview of a session's chat from the agent report."""
    if not isinstance(chat, dict):
        return None
    msgs = []
    for m in chat.get("messages", [])[-10:] if isinstance(chat.get("messages"), list) else []:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
            msgs.append({"role": m["role"], "text": str(m.get("text", ""))[:400]})
    try:
        count = int(chat.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {"title": str(chat.get("title") or "")[:120], "count": count, "messages": msgs}


def _num(v):
    """A non-negative number from the agent report, or None."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def _as_list(v):
    """PowerShell's ConvertTo-Json turns a one-item array into a bare object: accept both."""
    return v if isinstance(v, list) else [v] if v else []


def clean_sleep_inputs(si):
    """What the agent reports for auto-sleep: stream, updates, downloads, power."""
    if not isinstance(si, dict):
        return {}
    strings = lambda v: [str(x)[:80] for x in _as_list(v)[:10]]
    return {"apollo_stream": bool(si.get("apollo_stream")),
            "apollo_last_end": _num(si.get("apollo_last_end")),
            "updates": strings(si.get("updates")),
            "downloads": strings(si.get("downloads")),
            "rx_bps": _num(si.get("rx_bps")),
            "cpu_w": _num(si.get("cpu_w")),
            "gpu_w": _num(si.get("gpu_w"))}


def pi_leds_mode():
    try:
        return PI_LEDS_MODE.read_text().strip()
    except OSError:
        return None   # pi-leds not installed


class WakeError(Exception):
    """The magic packet could not be sent."""


class State:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.locator = Locator(cfg["PC_MACS"].split(","), cfg["SCAN_SUBNET"], _state_file(),
                               cfg.get("PC_IP", ""))
        self.probe = None
        self.probe_at = 0.0
        self.agent = None
        self.agent_at = 0.0          # monotonic
        self.last_wake = None        # wall clock
        self.last_wake_by = ""       # "the page" or "the room sensor"
        self.last_wake_mono = -1e9
        self.fails = {}              # ip -> [monotonic timestamps]
        self.login_lock = threading.Lock()
        self.lights_file = _state_file().parent / "pc-lights"
        self.notifier = notify.Notifier(_state_file().parent)
        self.autosleep = autosleep.AutoSleep(_state_file().parent, self.notifier)
        self.room = room.Room(_state_file().parent, self.notifier,
                              wake=lambda: self.wake("the room sensor"), pc_on=self.agent_fresh)
        self.autosleep.room = self.room
        try:
            self.pc_lights_want = self.lights_file.read_text().strip() or None
        except OSError:
            self.pc_lights_want = None   # nothing requested yet: the agent leaves the lights alone

    def set_pc_lights(self, want: str) -> None:
        self.pc_lights_want = want
        try:
            self.lights_file.write_text(want + "\n")
        except OSError:
            pass

    def agent_fresh(self) -> bool:
        return self.agent is not None and time.monotonic() - self.agent_at < AGENT_STALE

    def probe_pc(self) -> dict:
        with self.lock:
            if self.probe and time.monotonic() - self.probe_at < STATUS_TTL:
                return self.probe
            fresh = self.agent and time.monotonic() - self.agent_at < AGENT_STALE
            self.locator.agent_ip = self.agent.get("ip") if fresh else None
            # Sweep the subnet for the PC's MAC: often while a wake is in progress (the PC may
            # come back with a new DHCP address), rarely otherwise.
            waking = self.last_wake and time.time() - self.last_wake < WAKE_WINDOW
            every = 15 if waking else 60 if not self.locator.ip else 300
            ip, ms = self.locator.find(self.pool, every)
            apollo = ms is not None and tcp_open(ip, int(self.cfg["APOLLO_PORT"]))
            self.probe = {"ip": ip, "ping_ms": ms, "apollo": apollo}
            self.probe_at = time.monotonic()
            return self.probe

    def status(self, room_s: int = room.SHOW_SCORES) -> dict:
        probe = self.probe_pc()
        age = time.monotonic() - self.agent_at if self.agent else None
        fresh = age is not None and age < AGENT_STALE
        agent = self.agent or {}
        return {
            "pc": {"online": probe["ping_ms"] is not None, "ping_ms": probe["ping_ms"],
                   "ip": probe["ip"]},
            "apollo": {"up": probe["apollo"], "port": int(self.cfg["APOLLO_PORT"]),
                       "service": agent.get("apollo_service") if fresh else None},
            "agent": {"fresh": fresh, "age_s": None if age is None else round(age),
                      "sessions": agent.get("sessions", []) if fresh else [],
                      "rc_servers": agent.get("rc_servers") if fresh else None,
                      "uptime_s": agent.get("uptime_s") if fresh else None},
            "last_wake": self.last_wake,
            "pi_leds": pi_leds_mode(),
            "pc_lights": {"want": self.pc_lights_want,
                          "applied": agent.get("pc_lights") if fresh else None},
            "notify": {"settings": self.notifier.settings, "recent": self.notifier.recent()},
            "autosleep": self.autosleep.status(fresh),
            "vault": vault_status.read(),
            "room": self.room.status(room_s),
            "now": time.time(),
        }

    def wake(self, by: str = "the page") -> bool:
        with self.lock:
            if time.monotonic() - self.last_wake_mono < WAKE_COOLDOWN:
                return False
            try:
                wol.send(self.cfg["PC_MAC"], self.cfg["WOL_BROADCAST"], self.cfg["WOL_SOURCE_IP"])
            except (OSError, ValueError) as e:      # e.g. WOL_SOURCE_IP is no longer this Pi's address
                print(f"wake NOT sent: {e}", flush=True)
                raise WakeError(str(e)) from e
            self.last_wake_mono = time.monotonic()
            self.last_wake = time.time()
            self.last_wake_by = by
            self.probe = None   # next status call probes fresh
            return True

    def locked_out(self, ip: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self.fails.get(ip, []) if now - t < LOGIN_WINDOW]
        self.fails[ip] = recent
        return len(recent) >= LOGIN_MAX_FAILS

    def record_fail(self, ip: str) -> None:
        self.fails.setdefault(ip, []).append(time.monotonic())


# ---------------------------------------------------------------- HTTP

STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
                ".webmanifest": "application/manifest+json"}
# Served without login: browsers fetch icons and the manifest without cookies.
PUBLIC_FILES = {"/app.css", "/app.js", "/icon.svg", "/icon-192.png", "/icon-512.png",
                "/icon-maskable-512.png", "/apple-touch-icon.png", "/favicon.ico",
                "/manifest.webmanifest"}
PUBLIC_ALIASES = {"/apple-touch-icon-precomposed.png": "/apple-touch-icon.png"}
PI_LEDS_MODE = Path("/var/lib/pi-leds/mode")          # written by the root pi-leds tool
LOGIN_ERRORS = {"bad": "Wrong password.",
                "locked": "Too many attempts. Try again in 15 minutes."}


class Handler(BaseHTTPRequestHandler):
    server_version = "pc-waker"
    sys_version = ""
    state: State = None  # set in main()
    timeout = 30         # a client that stops in the middle of a request doesn't keep its thread forever

    # -- helpers
    def log_message(self, fmt, *args):
        sys.stdout.write(f"{self.client_address[0]} {fmt % args}\n")
        sys.stdout.flush()

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        headers = dict(headers or {})
        self.send_header("Cache-Control", headers.pop("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                         "form-action 'self'; base-uri 'none'")
        self.send_header("Permissions-Policy",
                         "accelerometer=(), ambient-light-sensor=(), autoplay=(), "
                         "bluetooth=(), camera=(), clipboard-read=(), "
                         "clipboard-write=(self), display-capture=(), "
                         "encrypted-media=(), fullscreen=(self), geolocation=(), "
                         "gyroscope=(), hid=(), magnetometer=(), microphone=(), "
                         "midi=(), payment=(), serial=(), usb=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, code, obj):
        self.send(code, json.dumps(obj), "application/json")

    def redirect(self, where, headers=None):
        self.send(303, "", headers={"Location": where, **(headers or {})})

    def cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def authed(self) -> bool:
        return valid_session(self.state.cfg, self.cookie(COOKIE))

    def body(self, limit=65536) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 <= n <= limit:   # read(-1) would read until the client hangs up
            raise ValueError("body too large")
        return self.rfile.read(n)

    def same_origin_api(self) -> bool:
        # SameSite=Strict already keeps the cookie off cross-site requests; the custom
        # header additionally forces a CORS preflight, which this server never answers.
        return self.headers.get("X-Requested-With") == "pc-waker"

    def static(self, name):
        path = (STATIC / name).resolve()
        if path.parent != STATIC.resolve() or not path.is_file():
            return self.send(404, "not found")
        cache = {"Cache-Control": "public, max-age=86400"} if path.suffix in (".png", ".ico") else None
        self.send(200, path.read_bytes(), STATIC_TYPES.get(path.suffix, "application/octet-stream"),
                  cache)

    # -- routes
    def do_HEAD(self):
        self.do_GET()

    def _method_not_allowed(self):
        # Without these, BaseHTTPRequestHandler answers a bare 501 with none of
        # send()'s security headers and no Allow (RFC 9110 MUST on 405).
        self.send(405, "method not allowed", headers={"Allow": "GET, HEAD, POST"})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = _method_not_allowed

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            if not self.authed():
                return self.redirect("/login")
            return self.send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/login":
            if self.authed():
                return self.redirect("/")
            err = LOGIN_ERRORS.get(parse_qs(url.query).get("e", [""])[0], "")
            page = (STATIC / "login.html").read_text(encoding="utf-8")
            page = page.replace("{{error}}", html.escape(err))
            return self.send(200, page, "text/html; charset=utf-8")
        if url.path == "/api/status":
            if not self.authed():
                return self.json(401, {"error": "login required"})
            # ?room_s=N: N seconds of room-sensor scores (default 300, max 1 h), for tuning.
            try:
                room_s = min(max(int(parse_qs(url.query).get("room_s", ["300"])[0]), 10), 3600)
            except ValueError:
                room_s = 300
            return self.json(200, self.state.status(room_s))
        if url.path == "/api/events":
            # The app's notification service long-polls here with the WebView's login cookie.
            if not self.authed():
                return self.json(401, {"error": "login required"})
            q = parse_qs(url.query)
            try:
                since = int(q["since"][0]) if q.get("since", [""])[0] else None
                wait = min(max(int(q.get("wait", ["0"])[0]), 0), 300)
            except ValueError:
                return self.json(400, {"error": "bad request"})
            try:
                return self.json(200, self.state.notifier.wait(since, wait))
            except (BrokenPipeError, ConnectionResetError):
                return None   # the phone dropped the long-poll (network change): nothing to do
        path = PUBLIC_ALIASES.get(url.path, url.path)
        if path in PUBLIC_FILES:
            return self.static(path.lstrip("/"))
        self.send(404, "not found")

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            # The PC agent reports up to 50 sessions with their chats, far over the form limit.
            data = self.body(1 << 20 if path == "/api/agent" else 65536)
        except ValueError:
            return self.send(413, "too large")
        ip = self.client_address[0]

        if path == "/login":
            pw = parse_qs(data.decode("utf-8", "replace")).get("password", [""])[0]
            # One check at a time: parallel guesses must not all pass the lockout before the first one is counted.
            with self.state.login_lock:
                if self.state.locked_out(ip):
                    return self.redirect("/login?e=locked")
                ok = check_password(pw, self.state.cfg["PASSWORD_HASH"])
                if not ok:
                    self.state.record_fail(ip)
            if not ok:
                self.log_message("login FAILED")
                time.sleep(1)
                return self.redirect("/login?e=bad")
            self.log_message("login ok")
            max_age = int(self.state.cfg["SESSION_DAYS"]) * 86400
            return self.redirect("/", {"Set-Cookie": f"{COOKIE}={make_session(self.state.cfg)}; "
                                       f"Max-Age={max_age}; Path=/; HttpOnly; SameSite=Strict"})

        if path == "/logout":
            return self.redirect("/login", {"Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/; "
                                            "HttpOnly; SameSite=Strict"})

        if path == "/api/wake":
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            try:
                sent = self.state.wake()
            except WakeError as e:
                return self.json(502, {"error": f"could not send the wake packet: {e}"})
            if not sent:
                return self.json(429, {"error": f"wait {WAKE_COOLDOWN}s between wake requests"})
            self.log_message("WAKE sent")
            return self.json(200, {"ok": True, "sent_at": self.state.last_wake})

        if path == "/api/pc-lights":
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            try:
                want = "on" if json.loads(data or b"{}").get("on") else "off"
            except (ValueError, AttributeError):
                return self.json(400, {"error": "bad request"})
            self.state.set_pc_lights(want)
            self.log_message(f"PC lights {want} requested")
            return self.json(200, {"ok": True, "requested": want})

        if path == "/api/pi-leds":
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            try:
                want = "on" if json.loads(data or b"{}").get("on") else "off"
            except (ValueError, AttributeError):
                return self.json(400, {"error": "bad request"})
            # The root unit pi-leds-request.path watches this file and does the switching.
            (_state_file().parent / "pi-leds-request").write_text(want + "\n")
            self.log_message(f"Pi LEDs {want} requested")
            return self.json(200, {"ok": True, "requested": want})

        if path == "/api/notify-settings":
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            try:
                new = json.loads(data or b"{}")
                if not isinstance(new, dict):
                    raise ValueError
                settings = self.state.notifier.update_settings(new)
            except (ValueError, TypeError, KeyError):
                return self.json(400, {"error": "bad settings"})
            self.log_message(f"notification settings {settings}")
            return self.json(200, {"ok": True, "settings": settings})

        if path in ("/api/autosleep", "/api/stay-awake"):
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            try:
                new = json.loads(data or b"{}")
                if not isinstance(new, dict):
                    raise ValueError
                if path == "/api/stay-awake":
                    minutes = int(new.get("minutes", autosleep.STAY_AWAKE_MIN))
                    if not 1 <= minutes <= 24 * 60:
                        raise ValueError
                    until = self.state.autosleep.stay_awake(minutes)
                    self.log_message(f"stay awake until {time.strftime('%H:%M', time.localtime(until))}")
                    return self.json(200, {"ok": True, "until": until})
                settings = self.state.autosleep.update_settings(new)
            except (ValueError, TypeError, KeyError):
                return self.json(400, {"error": "bad request"})
            self.log_message(f"auto-sleep settings {settings}")
            return self.json(200, {"ok": True, "settings": settings})

        if path == "/api/room-settings":
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            try:
                new = json.loads(data or b"{}")
                if not isinstance(new, dict):
                    raise ValueError
                settings = self.state.room.update_settings(new)
            except (ValueError, TypeError, KeyError):
                return self.json(400, {"error": "bad settings"})
            self.log_message(f"room settings {settings}")
            return self.json(200, {"ok": True, "settings": settings})

        if path == "/api/room":
            # The ESP32 room sensor (the room-presence project) posts its scores every 2 s.
            token = self.state.cfg.get("ROOM_TOKEN", "")
            auth = self.headers.get("Authorization", "")
            if not token or not hmac.compare_digest(auth.encode(), f"Bearer {token}".encode()):
                return self.json(401, {"error": "bad token"})
            try:
                report = json.loads(data)
                scores = [(float(x[0]), int(x[1])) for x in report["scores"][:120] if math.isfinite(float(x[0]))]
                clean = {"scores": scores, "fw": str(report.get("fw", ""))[:20],
                         "uptime_s": _num(report.get("uptime_s")),
                         "rssi": int(report.get("rssi", 0)), "channel": int(report.get("channel", 0)),
                         "ip": ip,
                         # Firmware counters (pings, CSI packets by kind), shown on the card.
                         "diag": {str(k)[:20]: v if isinstance(v, (int, float)) else str(v)[:20]
                                  for k, v in list((report.get("diag") or {}).items())[:12]}}
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                return self.json(400, {"error": "bad report"})
            self.state.room.on_report(clean)
            return self.json(200, {"ok": True})

        if path == "/api/test-notification":
            if not (self.authed() and self.same_origin_api()):
                return self.json(401, {"error": "login required"})
            self.state.notifier.emit("test", "PC Waker test", "Notifications work.",
                                     f"test:{time.time()}")
            return self.json(200, {"ok": True})

        if path == "/api/agent":
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), f"Bearer {self.state.cfg['AGENT_TOKEN']}".encode()):
                return self.json(401, {"error": "bad token"})
            try:
                report = json.loads(data)
                sessions = [{"id": str(s.get("id") or "")[:64],
                             "name": str(s.get("name", ""))[:80], "title": str(s.get("title") or "")[:120],
                             "cwd": str(s.get("cwd", ""))[:200], "status": str(s.get("status", ""))[:20],
                             "kind": s.get("kind") if s.get("kind") in ("remote", "desktop", "cli") else "cli",
                             "activity": str(s.get("activity") or "")[:200],
                             "started": int(s.get("started") or 0) // 1000 or None,
                             "updated": int(s.get("updated") or 0) // 1000 or None,
                             "chat": clean_chat(s.get("chat")),
                             # For notifications: why it waits, when the status last changed (ms),
                             # last transcript write and last API error (s).
                             "waiting_for": str(s.get("waiting_for") or "")[:40],
                             "status_at": int(s.get("status_at") or 0),
                             "last_write": _num(s.get("last_write")),
                             "error_at": _num(s.get("error_at")),
                             "error": str(s.get("error") or "")[:200]}
                            for s in report.get("sessions", [])[:50]]
                clean = {"sessions": sessions,
                         "rc_servers": int(report.get("rc_servers", 0)),
                         "uptime_s": int(report.get("uptime_s", 0)),
                         "apollo_service": str(report.get("apollo_service", ""))[:30],
                         "ip": self._agent_ip(report.get("nics", [])),
                         "pc_lights": report.get("pc_lights") if report.get("pc_lights") in ("on", "off") else None,
                         "input_idle_s": _num(report.get("input_idle_s")),
                         "sleep_inputs": clean_sleep_inputs(report.get("sleep_inputs")),
                         "last_sleep_at": _num(report.get("last_sleep_at")),
                         "sleeps": [{"sleep": _num(r.get("sleep")), "wake": _num(r.get("wake")),
                                     "source": str(r.get("source") or "")[:60]}
                                    for r in _as_list(report.get("sleeps"))[:60] if isinstance(r, dict)]}
            except (ValueError, TypeError, AttributeError):
                return self.json(400, {"error": "bad report"})
            with self.state.lock:
                self.state.agent, self.state.agent_at = clean, time.monotonic()
            self.state.notifier.observe(sessions, clean["input_idle_s"])
            sleep = self.state.autosleep.on_report(clean, self.state.last_wake, self.state.last_wake_by)
            # The reply carries the lights state the page asked for and the auto-sleep decision;
            # the agent applies both.
            return self.json(200, {"ok": True, "pc_lights": self.state.pc_lights_want, "sleep": sleep})

        self.send(404, "not found")

    def _agent_ip(self, nics):
        """The IPv4 the agent reports for the PC's preferred NIC (wired first), if it is in our subnet."""
        loc = self.state.locator
        best = None
        for nic in nics[:10] if isinstance(nics, list) else []:
            try:
                mac, ip = locate.norm_mac(str(nic["mac"])), ipaddress.ip_address(str(nic["ip"]))
            except (KeyError, TypeError, ValueError):
                continue
            if mac in loc.macs and ip in loc.subnet:
                rank = loc.macs.index(mac)
                if best is None or rank < best[0]:
                    best = (rank, str(ip))
        return best[1] if best else None


# ---------------------------------------------------------------- CLI

def prompt_password() -> str:
    while True:
        pw = getpass.getpass("New password (min 12 chars): ")
        if len(pw) < 12:
            print("Too short.")
        elif pw != getpass.getpass("Repeat: "):
            print("Did not match.")
        else:
            return pw


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "setup":
        env = read_env(ENV_FILE)
        updates = {k: v for k, v in DEFAULTS.items() if k not in env}
        updates.setdefault("SECRET_KEY", env.get("SECRET_KEY") or secrets.token_hex(32))
        updates.setdefault("AGENT_TOKEN", env.get("AGENT_TOKEN") or secrets.token_urlsafe(32))
        if not env.get("PASSWORD_HASH"):
            updates["PASSWORD_HASH"] = hash_password(prompt_password())
        write_env(ENV_FILE, updates)
        print(f"Wrote {ENV_FILE}")
    elif cmd == "set-password":
        write_env(ENV_FILE, {"PASSWORD_HASH": hash_password(prompt_password())})
        print("Password changed. Restart the service: sudo systemctl restart pc-waker")
    elif cmd == "agent-token":
        print(load_config()["AGENT_TOKEN"])
    elif cmd == "room-token":
        cfg = load_config()
        if not cfg.get("ROOM_TOKEN"):
            cfg["ROOM_TOKEN"] = secrets.token_urlsafe(32)
            write_env(ENV_FILE, {"ROOM_TOKEN": cfg["ROOM_TOKEN"]})
            print("Created. Restart the service: sudo systemctl restart pc-waker", file=sys.stderr)
        print(cfg["ROOM_TOKEN"])
    elif cmd == "find-pc":
        cfg = dict(DEFAULTS)
        cfg.update(read_env(ENV_FILE))
        loc = Locator(cfg["PC_MACS"].split(","), cfg["SCAN_SUBNET"], _state_file(), cfg.get("PC_IP", ""))
        with ThreadPoolExecutor(max_workers=3) as pool:
            ip, ms = loc.find(pool, sweep_interval=0)
        print(f"{ip} {ms} ms" if ms is not None else f"offline (last known {ip})")
        sys.exit(0 if ms is not None else 1)
    elif cmd == "serve":
        cfg = load_config()
        Handler.state = State(cfg)
        threading.Thread(target=vault_status.watch, args=(Handler.state.notifier,), daemon=True).start()
        threading.Thread(target=Handler.state.room.watch, daemon=True).start()
        srv = ThreadingHTTPServer((cfg["BIND"], int(cfg["PORT"])), Handler)
        srv.daemon_threads = True
        print(f"pc-waker listening on {cfg['BIND']}:{cfg['PORT']}", flush=True)
        srv.serve_forever()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
