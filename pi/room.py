"""Room presence from the Wi-Fi CSI sensor (an ESP32, see D:\\projekty\\room-presence).

Every second the ESP32 measures how much the Wi-Fi signal from the router wobbled (the "score")
and posts the scores here every 2 s. A moving person makes it wobble; an empty or still room doesn't.

The Pi decides:
  * motion       = at least MOTION_HITS seconds above the threshold within MOTION_WINDOW seconds.
                   Threshold = a fixed value from the page, or (auto) sensitivity x the quiet
                   baseline, the 10th percentile of the last hour's scores.
  * present      = motion within the last `present_min` minutes. Blocks auto-sleep.
  * entered      = motion after the room was empty for `empty_min` minutes. Wakes the PC if it
                   is off, inside the wake hours.
"""
import json
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import notify

DEFAULTS = {"block_sleep": True, "present_min": 10, "wake_on_enter": True,
            "wake_from": "07:00", "wake_to": "23:00", "empty_min": 20,
            "sensitivity": 4.0, "threshold": 0.0}   # threshold 0 = auto
SENSOR_STALE = 30            # no report for this long = sensor offline
OFFLINE_NOTIFY_S = 15 * 60   # tell the phone once the sensor has been gone this long
MOTION_HITS = 2
MOTION_WINDOW = 5
BASELINE_S = 3600
BASELINE_EVERY = 30
MIN_FRAMES = 10              # seconds with fewer CSI packets are ignored
ROOM_WAKE_COOLDOWN = 15 * 60
KEEP_DAYS = 7
SHOW_SCORES = 300            # seconds of scores sent to the page


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _ago(s: float) -> str:
    m = int(s // 60)
    return "just now" if m < 1 else f"{m} min ago" if m < 90 else f"{m // 60} h {m % 60} min ago"


def clean_settings(new: dict, old: dict) -> dict:
    out = dict(old)
    for k in ("block_sleep", "wake_on_enter"):
        if k in new:
            out[k] = bool(new[k])
    for k in ("wake_from", "wake_to"):
        if k in new:
            v = notify._hhmm(str(new[k]))
            out[k] = f"{v // 60:02d}:{v % 60:02d}"
    for k, lo, hi in (("present_min", 1, 120), ("empty_min", 2, 240)):
        if k in new:
            v = int(new[k])
            if not lo <= v <= hi:
                raise ValueError(k)
            out[k] = v
    if "sensitivity" in new:
        v = float(new["sensitivity"])
        if not 1.2 <= v <= 50:
            raise ValueError("sensitivity")
        out["sensitivity"] = round(v, 2)
    if "threshold" in new:
        v = float(new["threshold"] or 0)
        if not 0 <= v < 1:
            raise ValueError("threshold")
        out["threshold"] = v
    return out


class Room:
    def __init__(self, state_dir: Path, notifier, wake, pc_on):
        """`wake()` sends WoL and returns True if it was sent; `pc_on()` says if the PC is up."""
        self.notifier = notifier
        self.wake_fn = wake
        self.pc_on = pc_on
        self.settings_file = state_dir / "room.json"
        self.log_file = state_dir / "room-log.json"
        self.lock = threading.Lock()
        self.settings = dict(DEFAULTS)
        self.settings.update(self._load(self.settings_file, {}))
        log = self._load(self.log_file, {})
        self.intervals = log.get("intervals", [])    # [[first motion, last motion], ...] closed visits
        self.last_motion = log.get("last_motion")    # wall clock
        self.visit_start = log.get("visit_start")    # first motion of the current/last visit
        self.wakes = log.get("wakes", [])            # [{"at", "sent"}]
        self.scores = deque(maxlen=BASELINE_S)       # (wall clock, score)
        self.hits = deque()                          # wall clock of seconds above the threshold
        self.baseline = None
        self.baseline_at = 0.0
        self.sensor = None                           # last report's metadata
        self.sensor_at = 0.0                         # monotonic
        self.offline_since = None                    # monotonic, for the offline notification
        self.watching_since = None                   # wall clock: scores arrive without a gap since then
        self.last_report = 0.0                       # wall clock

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
        cutoff = time.time() - KEEP_DAYS * 86400
        self.intervals = [iv for iv in self.intervals if iv[1] >= cutoff]
        self.wakes = [w for w in self.wakes if w["at"] >= cutoff]
        self._save(self.log_file, {"intervals": self.intervals, "last_motion": self.last_motion,
                                   "visit_start": self.visit_start, "wakes": self.wakes})

    def update_settings(self, new: dict) -> dict:
        with self.lock:
            self.settings = clean_settings(new, self.settings)
            self._save(self.settings_file, self.settings)
            return dict(self.settings)

    # ------------------------------------------------------------ scores in

    def threshold(self):
        if self.settings["threshold"]:
            return self.settings["threshold"]
        return self.baseline * self.settings["sensitivity"] if self.baseline else None

    def _update_baseline(self, now):
        if now - self.baseline_at < BASELINE_EVERY:
            return
        self.baseline_at = now
        vals = sorted(s for _, s in self.scores)
        if len(vals) >= 120:   # two minutes of data before the first auto threshold
            self.baseline = max(vals[len(vals) // 10], 1e-9)

    def on_report(self, report: dict) -> None:
        now = time.time()
        entered = False
        with self.lock:
            self.sensor = {k: report.get(k) for k in ("fw", "uptime_s", "rssi", "channel", "diag")}
            self.sensor["ip"] = report.get("ip")
            self.sensor_at = time.monotonic()
            if self.offline_since is not None and time.monotonic() - self.offline_since >= OFFLINE_NOTIFY_S:
                self.notifier.cancel("room-offline")
            self.offline_since = None
            scores = report["scores"]
            if self.watching_since is None or now - self.last_report > SENSOR_STALE:
                self.watching_since = now            # nobody watched the room before: it may not have been empty
            self.last_report = now
            for i, (score, frames) in enumerate(scores):
                t = now - (len(scores) - 1 - i)
                self.sensor["frames"] = frames
                if not score >= 0 or frames < MIN_FRAMES:   # also skips NaN
                    continue
                self.scores.append((t, score))
                th = self.threshold()
                if th is None or score <= th:
                    continue
                self.hits.append(t)
                while self.hits and self.hits[0] < t - MOTION_WINDOW:
                    self.hits.popleft()
                if len(self.hits) >= MOTION_HITS:
                    entered |= self._motion(t)
            self._update_baseline(now)
        if entered:
            self._maybe_wake(now)

    def _motion(self, t) -> bool:
        """Record motion at t. Returns True when this is someone entering an empty room."""
        s = self.settings
        prev = self.last_motion
        # Empty = watched the whole time without movement. After a sensor or Pi outage the count starts again.
        # Never "entered" on the very first motion ever seen (fresh install, unknown history).
        entered = prev is not None and t - max(prev, self.watching_since or t) >= s["empty_min"] * 60
        if prev is None or t - prev > s["present_min"] * 60:
            # A new visit: close the previous one.
            if prev is not None and self.visit_start is not None:
                self.intervals.append([self.visit_start, prev])
            self.visit_start = t
            self.last_motion = t
            self._save_log()
            print(f"room: movement, previous one {'never seen' if prev is None else _ago(t - prev)}", flush=True)
            return entered
        self.last_motion = t
        if int(t) // 60 != int(prev) // 60:
            self._save_log()   # at most once a minute
        return entered

    def _maybe_wake(self, now):
        s = self.settings
        window = {"quiet_on": True, "quiet_from": s["wake_from"], "quiet_to": s["wake_to"]}
        reason = None
        if not s["wake_on_enter"]:
            reason = "wake on entry is off"
        elif not notify.in_quiet_hours(window, datetime.now()):
            reason = f"outside wake hours {s['wake_from']}-{s['wake_to']}"
        elif self.pc_on():
            reason = "PC is already on"
        elif any(now - w["at"] < ROOM_WAKE_COOLDOWN for w in self.wakes):
            reason = "woke it less than 15 min ago"
        if reason:
            print(f"room: someone came in, not waking the PC: {reason}", flush=True)
            return
        try:
            sent = self.wake_fn()
        except Exception:      # already logged by the server; the sensor's report itself was fine
            sent = False
        with self.lock:
            self.wakes.append({"at": now, "sent": bool(sent)})
            self._save_log()
        print(f"room: someone came in, wake {'sent' if sent else 'NOT sent (cooldown or error)'}", flush=True)
        if sent:
            self.notifier.emit("room", "Waking the PC", "Someone came into the room.",
                               f"room-wake:{int(now)}", group="room", force_quiet=True)

    # ------------------------------------------------------------ outputs

    def fresh(self) -> bool:
        return self.sensor is not None and time.monotonic() - self.sensor_at < SENSOR_STALE

    def present(self, now=None) -> bool:
        now = now or time.time()
        return (self.last_motion is not None
                and now - self.last_motion < self.settings["present_min"] * 60)

    def sleep_blocker(self, now: float):
        """Text for the auto-sleep card while someone is in the room, else None."""
        if not (self.settings["block_sleep"] and self.fresh() and self.present(now)):
            return None
        return f"someone is in the room (moved {_ago(now - self.last_motion)})"

    def watch(self):
        """Background thread: a phone notification when the sensor has been offline a while."""
        while True:
            time.sleep(60)
            with self.lock:
                if self.sensor is None or self.fresh():
                    continue
                if self.offline_since is None:
                    self.offline_since = self.sensor_at
                gone = time.monotonic() - self.offline_since
                key = f"room-offline:{int(self.offline_since)}"
            if gone >= OFFLINE_NOTIFY_S:
                self.notifier.emit("room", "Room sensor offline",
                                   f"No data from the ESP32 for {int(gone // 60)} min. "
                                   "Presence won't keep the PC awake or wake it.",
                                   key, group="room-offline", force_quiet=True)

    def status(self, history_s: int = SHOW_SCORES) -> dict:
        with self.lock:
            now = time.time()
            age = time.monotonic() - self.sensor_at if self.sensor else None
            visits = [list(iv) for iv in self.intervals]
            if self.visit_start is not None and self.last_motion is not None:
                visits.append([self.visit_start, now if self.present(now) else self.last_motion])
            day0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            recent = [x for x in self.scores if now - x[0] <= history_s]
            th = self.threshold()
            return {
                "settings": dict(self.settings),
                "sensor": dict(self.sensor, age_s=round(age)) if self.sensor else None,
                "fresh": self.fresh(),
                "present": self.present(now),
                "last_motion": self.last_motion,
                "visit_start": self.visit_start,
                "threshold": th,
                "baseline": self.baseline,
                "auto": not self.settings["threshold"],
                "scores": [[round(now - t, 1), s] for t, s in recent],
                "today": [[max(a, day0), b] for a, b in visits if b >= day0],
                "visits": sorted(visits, key=lambda v: -v[0])[:8],
                "wakes": sorted(self.wakes, key=lambda w: -w["at"])[:5],
            }
