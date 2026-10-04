"""Automatic sleep: the Pi decides when the PC may sleep and tells the agent in its report reply.

The PC sleeps (S3) only when nothing blocks it (no Claude session working or waiting for you, no
Apollo stream, no Windows update install, no big download, not kept awake, nobody moving in the
room per the room sensor) and there has been no keyboard/mouse input for the set time. Two minutes before, the phone gets a
warning with a "Stay awake" button. Every sleep and wake is logged from Windows' own resume events.
"""
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

DEFAULTS = {"enabled": True, "idle_min": 30, "keep_awake_until": 0}
WARN_S = 120                 # warning this long before sleeping
STAY_AWAKE_MIN = 60          # the notification's "Stay awake" button
DOWNLOAD_BPS = 1_000_000     # sustained receive rate that counts as a big download
# Energy estimate. Measured by the agent: CPU package (RAPL) and GPU (nvidia-smi) while idle.
# Estimated: the rest of the PC, PSU efficiency and the draw in S3.
REST_W = 20.0                # motherboard, RAM, SSDs, fans, USB
PSU_EFF = 0.88
S3_W = 2.0
FALLBACK_IDLE_W = 45.0       # CPU+GPU idle guess until the first measurement
KEEP_SLEEPS = 200


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


class AutoSleep:
    def __init__(self, state_dir: Path, notifier):
        self.notifier = notifier
        self.settings_file = state_dir / "autosleep.json"
        self.log_file = state_dir / "sleep-log.json"
        self.lock = threading.Lock()
        self.settings = dict(DEFAULTS)
        self.settings.update(self._load(self.settings_file, {}))
        log = self._load(self.log_file, {})
        self.sleeps = log.get("sleeps", {})          # sleep start (Unix s, as text) -> record
        self.requests = log.get("requests", [])      # times the Pi told the PC to sleep
        self.idle_w = log.get("idle_w")              # measured CPU+GPU while idle (moving average)
        self.warning = None                          # {"at", "sleep_at", "idle"} while counting down
        self.last_report_at = 0.0                    # wall clock of the previous agent report
        self.last_uptime = None
        self.awake_since = None                      # a wake counts as activity: no sleep right after
        self.view = {}                               # last computed state, for the page
        self.room = None                             # room.Room, set by the server

    @staticmethod
    def _load(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save(path: Path, obj) -> None:
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(obj), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _save_log(self):
        self._save(self.log_file, {"sleeps": self.sleeps, "requests": self.requests[-KEEP_SLEEPS:],
                                   "idle_w": self.idle_w})

    # ------------------------------------------------------------ settings and buttons

    def update_settings(self, new: dict) -> dict:
        with self.lock:
            s = dict(self.settings)
            if "enabled" in new:
                s["enabled"] = bool(new["enabled"])
            if "idle_min" in new:
                v = int(new["idle_min"])
                if not 5 <= v <= 240:
                    raise ValueError("idle_min")
                s["idle_min"] = v
            if "keep_awake_until" in new:
                v = float(new["keep_awake_until"] or 0)
                if v and not time.time() < v < time.time() + 7 * 86400:
                    raise ValueError("keep_awake_until")
                s["keep_awake_until"] = v
            self.settings = s
            self._save(self.settings_file, s)
            if not s["enabled"] or s["keep_awake_until"] > time.time():
                self._cancel_warning()
            return dict(s)

    def stay_awake(self, minutes: int = STAY_AWAKE_MIN) -> float:
        until = time.time() + minutes * 60
        self.update_settings({"keep_awake_until": max(until, self.settings["keep_awake_until"])})
        self.notifier.emit("sleep", "PC stays awake", f"Auto-sleep is paused until {_hm(until)}.",
                           f"stay:{until}", group="autosleep", force_quiet=True)
        return until

    def _cancel_warning(self):
        if self.warning:
            self.warning = None
            self.notifier.cancel("autosleep")

    # ------------------------------------------------------------ decision

    def blockers(self, agent: dict, now: float) -> list:
        why = []
        s = self.settings
        if not s["enabled"]:
            why.append("auto-sleep is off")
        if s["keep_awake_until"] > now:
            why.append(f"kept awake until {_hm(s['keep_awake_until'])}")
        busy = sum(1 for x in agent["sessions"] if x["status"] == "busy")
        waiting = sum(1 for x in agent["sessions"] if x["status"] == "waiting")
        if busy:
            why.append(f"Claude is working ({busy})" if busy > 1 else "Claude is working")
        if waiting:
            why.append("Claude is waiting for you")
        si = agent.get("sleep_inputs") or {}
        if si.get("apollo_stream"):
            why.append("Apollo stream active")
        for u in si.get("updates") or []:
            why.append(u)
        for d in si.get("downloads") or []:
            why.append(d)
        rx = si.get("rx_bps")
        if rx and rx > DOWNLOAD_BPS:
            why.append(f"downloading {rx / 1e6:.1f} MB/s")
        here = self.room.sleep_blocker(now) if self.room else None
        if here:
            why.append(here)
        return why

    def on_report(self, agent: dict, last_wol=None, wol_by="the page") -> bool:
        """Called with each cleaned agent report. Returns True when the PC should sleep now."""
        now = time.time()
        with self.lock:
            self._track_sleep(agent, now, last_wol, wol_by)
            idle = agent.get("input_idle_s")
            if idle is not None:
                # Waking the PC (e.g. from the phone) is activity even though nobody typed.
                idle = min(idle, now - self.awake_since)
            self._merge_sleeps(agent.get("sleeps"))
            self._sample_power(agent, idle)
            why = self.blockers(agent, now)
            if idle is None:
                why.append("no input information from the PC")
            limit = self.settings["idle_min"] * 60
            sleep = False
            if why:
                self._cancel_warning()
            elif self.warning:
                if idle < self.warning["idle"]:              # someone used the PC: start over
                    self._cancel_warning()
                elif now >= self.warning["sleep_at"]:
                    self.warning = None
                    self.requests.append(now)
                    self._save_log()
                    sleep = True
            elif idle >= limit - WARN_S:
                sleep_at = now + WARN_S
                self.warning = {"at": now, "sleep_at": sleep_at, "idle": idle}
                self.notifier.emit(
                    "sleep", "PC goes to sleep in 2 minutes",
                    f"Idle for {int(idle // 60)} min and nothing is running. Sleeping at {_hm(sleep_at)}.",
                    f"warn:{now}", group="autosleep",
                    actions=[{"label": f"Stay awake {STAY_AWAKE_MIN} min", "post": "/api/stay-awake",
                              "body": {"minutes": STAY_AWAKE_MIN}}])
            self.view = {"blockers": why, "input_idle_s": idle, "limit_s": limit,
                         "sleep_at": self.warning["sleep_at"] if self.warning else None,
                         "requested": sleep, "cpu_w": (agent.get("sleep_inputs") or {}).get("cpu_w"),
                         "gpu_w": (agent.get("sleep_inputs") or {}).get("gpu_w"),
                         "rx_bps": (agent.get("sleep_inputs") or {}).get("rx_bps"), "at": now}
            if sleep:
                print(f"auto-sleep: telling the PC to sleep (idle {int(idle)} s)", flush=True)
            return sleep

    def _track_sleep(self, agent, now, last_wol, wol_by="the page"):
        """Log a sleep from a gap in the reports: same boot (uptime kept growing) and Windows
        logged "entering sleep" (Kernel-Power 42) during the gap. Wake = first report after it."""
        gap = now - self.last_report_at if self.last_report_at else 0
        up = agent.get("uptime_s")
        if self.awake_since is None:
            self.awake_since = now          # Pi (re)started: play safe, as if the PC just woke
        if gap > 90:
            self.awake_since = now
            slept = agent.get("last_sleep_at")
            same_boot = up is not None and self.last_uptime is not None and up > self.last_uptime
            if same_boot and slept and self.last_report_at - 60 <= slept <= now:
                self._add_sleep(slept, now, f"Wake-on-LAN from {wol_by}"
                                if last_wol and slept <= last_wol <= now else "")
        self.last_report_at, self.last_uptime = now, up

    def _add_sleep(self, start, wake, source):
        for r in self.sleeps.values():
            if abs(r["sleep"] - start) < 120:
                return
        auto = any(-10 <= start - q <= 120 for q in self.requests)
        self.sleeps[str(int(start))] = {"sleep": start, "wake": wake, "auto": auto, "source": source}
        for k in sorted(self.sleeps, key=float)[:-KEEP_SLEEPS]:
            del self.sleeps[k]
        self._save_log()
        print(f"sleep logged: {_hm(start)}-{_hm(wake)} {'auto' if auto else 'manual'} {source}", flush=True)

    def _sample_power(self, agent, idle):
        si = agent.get("sleep_inputs") or {}
        cpu, gpu = si.get("cpu_w"), si.get("gpu_w")
        # Only idle samples count: that is the draw sleeping replaces.
        # (The agent's first RAPL reading after a start is 0: skip it.)
        if not cpu or idle is None or idle < 300 or si.get("apollo_stream"):
            return
        if any(x["status"] == "busy" for x in agent["sessions"]):
            return
        w = cpu + (gpu or 0)
        self.idle_w = w if self.idle_w is None else self.idle_w * 0.98 + w * 0.02

    def _merge_sleeps(self, sleeps):
        if not isinstance(sleeps, list):
            return
        changed = False
        for r in sleeps[:60]:
            try:
                start, wake = float(r["sleep"]), float(r["wake"])
            except (KeyError, TypeError, ValueError):
                continue
            if not 0 < start < wake:
                continue
            key = str(int(start))
            if key in self.sleeps:
                continue
            near = [r for r in self.sleeps.values() if abs(r["sleep"] - start) < 120]
            if near:   # already logged from the report gap: take Windows' exact wake time
                if abs(near[0]["wake"] - wake) > 1:
                    near[0]["wake"] = wake
                    near[0]["source"] = near[0]["source"] or str(r.get("source") or "")[:60]
                    changed = True
                continue
            # An automatic sleep starts within a few seconds of the Pi's request.
            auto = any(-10 <= start - q <= 120 for q in self.requests)
            self.sleeps[key] = {"sleep": start, "wake": wake, "auto": auto,
                                "source": str(r.get("source") or "")[:60]}
            changed = True
        if changed:
            for k in sorted(self.sleeps, key=float)[:-KEEP_SLEEPS]:
                del self.sleeps[k]
            self._save_log()

    # ------------------------------------------------------------ page

    def status(self, agent_fresh: bool) -> dict:
        with self.lock:
            now = time.time()
            monday = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            monday -= timedelta(days=monday.weekday())
            week0 = monday.timestamp()
            auto_h = all_h = 0.0
            for r in self.sleeps.values():
                h = max(0.0, r["wake"] - max(r["sleep"], week0)) / 3600
                all_h += h
                if r["auto"]:
                    auto_h += h
            measured = self.idle_w is not None
            cpu_gpu = self.idle_w if measured else FALLBACK_IDLE_W
            awake_w = (cpu_gpu + REST_W) / PSU_EFF
            saved_w = awake_w - S3_W
            recent = sorted(self.sleeps.values(), key=lambda r: -r["sleep"])[:8]
            return {
                "settings": dict(self.settings),
                "now": {**self.view, "warning": bool(self.warning)} if agent_fresh else None,
                "week": {"auto_h": round(auto_h, 2), "all_h": round(all_h, 2),
                         "kwh": round(auto_h * saved_w / 1000, 2)},
                "power": {"cpu_gpu_idle_w": round(cpu_gpu, 1), "measured": measured,
                          "rest_w": REST_W, "psu_eff": PSU_EFF, "s3_w": S3_W,
                          "awake_w": round(awake_w), "saved_w": round(saved_w)},
                "recent": recent,
            }
