#!/usr/bin/env python3
"""Tests of the login, the request limits and the room sensor on the real server code.

    python3 pi/test_server.py        PASS/FAIL lines, exit 0 only if all pass (about 5 s)

Temporary state folder, 127.0.0.1 only, no wake packet is sent."""
import sys, os, tempfile, threading, time, socket, json, http.client, importlib
from pathlib import Path
pi = Path(__file__).resolve().parent; sys.path.insert(0, str(pi))
tmp = Path(tempfile.mkdtemp()); env = tmp / "pc-waker.env"; os.environ["PC_WAKER_ENV"] = str(env)
os.environ["STATE_DIRECTORY"] = str(tmp)
import server, room, wol, locate
wol.send = lambda *a, **k: None
locate.ping_ms = lambda ip: None; locate.Locator.sweep = lambda *a: False
cfg = dict(server.DEFAULTS, PASSWORD_HASH=server.hash_password("correct horse battery"), SECRET_KEY="k", AGENT_TOKEN="t", PC_MAC="00:00:00:00:00:01")
st = server.State(cfg); server.Handler.state = st; server.Handler.log_message = lambda *a: None
srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start(); port = srv.server_address[1]
fail = 0
def T(name, ok, info=""):
    global fail; fail += not ok; print(("PASS  " if ok else "FAIL  ") + name, info, flush=True)
# 1. parallel guesses against the lockout
tried = []; real = server.check_password
server.check_password = lambda pw, h: (tried.append(1), real(pw, h))[1]
class NoWait:                                    # the 1 s delay after a wrong password is not what is tested
    def __getattr__(self, k): return getattr(time, k)
    def sleep(self, s): time.sleep(min(s, .05))
server.time = NoWait()
def login(pw):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60); c.request("POST", "/login", f"password={pw}"); r = c.getresponse(); r.read(); return r.getheader("Location")
ts = [threading.Thread(target=login, args=(f"wrong{i}",)) for i in range(40)]
[t.start() for t in ts]; [t.join() for t in ts]
T("40 parallel guesses: only 5 are checked", len(tried) <= server.LOGIN_MAX_FAILS, f"checked={len(tried)}")
st.fails.clear(); tried.clear()
T("a right password still logs in", login("correct horse battery") == "/")
[login("nope") for _ in range(3)]
T("a right password after 3 wrong ones still logs in", login("correct horse battery") == "/")
# 2. negative length: must be refused at once, not read until the client hangs up
def raw(head, wait=2):
    s = socket.create_connection(("127.0.0.1", port)); s.sendall(head); s.settimeout(wait)
    try: return s.recv(100)
    except socket.timeout: return b"HANGS"
    finally: s.close()
from concurrent.futures import ThreadPoolExecutor
paths = ("/api/agent", "/login")
for path, r in zip(paths, ThreadPoolExecutor(4).map(lambda p: raw(f"POST {p} HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n".encode()), paths)):
    T(f"negative Content-Length on {path} is refused", b" 4" in r[:14], r[:30])
T("a half-sent request is dropped after a while", (server.Handler.timeout or 1e9) <= 60, f"timeout={server.Handler.timeout}")
# 3. room: a sensor outage is not an empty room
clock = [1_800_000_000.0]
class FakeTime:
    time = staticmethod(lambda: clock[0]); monotonic = staticmethod(lambda: clock[0]); sleep = staticmethod(lambda s: None)
room.time = FakeTime
def newroom(**s):
    woken = []; r = room.Room(Path(tempfile.mkdtemp()), st.notifier, wake=lambda: (woken.append(clock[0]), True)[1], pc_on=lambda: False)
    r.settings.update(threshold=0.1, wake_from="00:00", wake_to="23:59", **s); return r, woken
def feed(r, secs, score):
    for _ in range(int(secs // 2)): clock[0] += 2; r.on_report({"scores": [(score, 50), (score, 50)]})
r, w = newroom(); feed(r, 60, .01); feed(r, 20, .5); feed(r, 30*60, .01); feed(r, 10, .5)
T("coming into a room empty for 30 min wakes the PC", len(w) == 1, w)
r, w = newroom(); feed(r, 60, .01); feed(r, 20, .5); clock[0] += 3*3600; feed(r, 10, .5)
T("movement right after a 3 h sensor outage doesn't wake the PC", len(w) == 0, w)
feed(r, 40*60, .01); feed(r, 10, .5); T("...but coming in later does", len(w) == 1, w)
r, w = newroom(present_min=60, empty_min=20); feed(r, 60, .01); feed(r, 20, .5); feed(r, 30*60, .01); feed(r, 10, .5)
T("empty 20 min works also when present is set to 60 min", len(w) == 1, w)
r, w = newroom(); feed(r, 60, .01); feed(r, 20, float("nan"))
T("a broken score is not movement", r.last_motion is None, r.last_motion)
# 4. wake that can't be sent
def boom(*a, **k): raise OSError(99, "Cannot assign requested address")
wol.send = boom; st.last_wake_mono = -1e9
c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
try:
    c.request("POST", "/api/wake", "{}", {"Cookie": f"{server.COOKIE}={server.make_session(cfg)}", "X-Requested-With": "pc-waker"}); code = c.getresponse().status
except Exception as e: code = type(e).__name__
T("a wake that can't be sent says so", code == 502, code)
print(fail, "failed", flush=True); os._exit(fail > 0)
