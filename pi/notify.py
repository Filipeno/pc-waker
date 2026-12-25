"""Phone notifications: turns changes in the PC agent's session reports into events for the app.

The phone app (Mission Control, via mc-pi) keeps one long-poll open on /api/events and shows each delivered event as a
notification. Every event carries a dedupe key, so each one fires at most once, even across restarts.
"""
import json
import threading
import time
from datetime import datetime
from pathlib import Path

DEFAULT_SETTINGS = {
    "muted": False,          # nothing is delivered (events are still listed on the page)
    "quiet_on": True,        # during quiet hours events arrive silently (no sound, no pop-up)
    "quiet_from": "22:00",
    "quiet_to": "07:00",
    "away_only": True,       # skip Claude events while someone is using the PC
    "stuck_min": 20,         # a working session with no transcript progress this long is "stuck"
}
AWAY_AFTER_S = 180       # no keyboard/mouse input at the PC for this long = you're away
ERROR_FRESH_S = 600      # only errors newer than this notify (the agent re-reads old transcripts)
DONE_AFTER_ERROR_S = 120 # an error ends the turn too; don't also say "finished"
KEEP_EVENTS = 200
DELIVER_MAX_AGE = 6 * 3600   # after a long disconnect, don't replay older events
DELIVER_MAX_COUNT = 10


def _hhmm(s: str):
    h, m = s.split(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(s)
    return h * 60 + m


def in_quiet_hours(settings: dict, now: datetime) -> bool:
    if not settings.get("quiet_on"):
        return False
    start, end, cur = _hhmm(settings["quiet_from"]), _hhmm(settings["quiet_to"]), now.hour * 60 + now.minute
    return start <= cur < end if start <= end else cur >= start or cur < end   # may cross midnight


def clean_settings(new: dict, old: dict) -> dict:
    """Validate a settings update from the page. Raises ValueError on bad input."""
    out = dict(old)
    for k in ("muted", "quiet_on", "away_only"):
        if k in new:
            out[k] = bool(new[k])
    for k in ("quiet_from", "quiet_to"):
        if k in new:
            v = str(new[k])
            _hhmm(v)
            out[k] = f"{_hhmm(v) // 60:02d}:{_hhmm(v) % 60:02d}"
    if "stuck_min" in new:
        v = int(new["stuck_min"])
        if not 5 <= v <= 240:
            raise ValueError("stuck_min")
        out["stuck_min"] = v
    return out


class Notifier:
    def __init__(self, state_dir: Path):
        self.settings_file = state_dir / "notify-settings.json"
        self.events_file = state_dir / "events.json"
        self.cond = threading.Condition()
        self.settings = dict(DEFAULT_SETTINGS)
        self.settings.update(self._load(self.settings_file, {}))
        self.events = self._load(self.events_file, [])[-KEEP_EVENTS:]
        self.sessions = {}          # sessionId -> last seen {"status", "title", "at"}
        self.last_report = 0.0      # wall clock of the previous agent report

    @staticmethod
    def _load(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save(self, path: Path, obj) -> None:
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    # ------------------------------------------------------------ settings

    def update_settings(self, new: dict) -> dict:
        with self.cond:
            self.settings = clean_settings(new, self.settings)
            self._save(self.settings_file, self.settings)
            return dict(self.settings)

    # ------------------------------------------------------------ events

    def emit(self, kind: str, title: str, body: str, key: str, *, open_hash: str = "",
             group: str = "", claude: bool = False, input_idle_s=None, actions=None,
             force_quiet: bool = False, hold: str = "") -> bool:
        """Record an event once per key and wake the waiting app. Returns True if it is new.

        `actions`: up to 3 buttons, each {"label", "post": "/api/...", "body": {...}}; the app POSTs
        the body with the login cookie. `force_quiet` sends it on the silent channel.
        `hold`: a reason to keep the event in the log only, never on the phone.
        """
        with self.cond:
            if any(e["key"] == key for e in self.events):
                return False
            s = self.settings
            why = hold
            if s["muted"] and kind != "cancel":
                why = "muted"
            elif claude and s["away_only"] and input_idle_s is not None and input_idle_s < AWAY_AFTER_S:
                why = "you were at the PC"
            last = self.events[-1]["id"] if self.events else 0
            # Millisecond ids never go backwards, even if events.json is lost.
            ev = {"id": max(last + 1, int(time.time() * 1000)), "at": time.time(), "kind": kind,
                  "title": title[:120], "body": body[:400], "key": key, "open": open_hash,
                  "group": group or key, "deliver": not why, "why": why,
                  "quiet": not why and (force_quiet or in_quiet_hours(s, datetime.now())),
                  "actions": (actions or [])[:3]}
            self.events.append(ev)
            self.events = self.events[-KEEP_EVENTS:]
            self._save(self.events_file, self.events)
            self.cond.notify_all()
            print(f"event {kind} {'delivered' if ev['deliver'] else 'held: ' + why}"
                  f"{' (quiet)' if ev['quiet'] else ''}: {title}", flush=True)
            return True

    def cancel(self, group: str) -> None:
        """Remove the phone notification of `group` (e.g. a sleep warning that no longer applies)."""
        self.emit("cancel", "", "", f"cancel:{group}:{time.time()}", group=group)

    def recent(self, n=8) -> list:
        with self.cond:
            shown = [e for e in self.events if e["kind"] != "cancel"]
            return [{k: e[k] for k in ("id", "at", "kind", "title", "body", "deliver", "why", "quiet")}
                    for e in shown[-n:]][::-1]

    def wait(self, since, timeout: float) -> dict:
        """Long-poll: delivered events newer than `since`, waiting up to `timeout` s for one."""
        with self.cond:
            last = self.events[-1]["id"] if self.events else 0
            if since is None or since > last:
                return {"last": last, "events": []}   # first connect: start from now, no replay
            deadline = time.monotonic() + timeout
            while True:
                fresh = [e for e in self.events if e["id"] > since and e["deliver"]
                         and time.time() - e["at"] < DELIVER_MAX_AGE]
                left = deadline - time.monotonic()
                if fresh or left <= 0:
                    break
                self.cond.wait(left)
            last = self.events[-1]["id"] if self.events else 0
            return {"last": last, "events": [
                {k: e[k] for k in ("id", "at", "kind", "title", "body", "open", "group", "quiet", "actions")}
                for e in fresh[-DELIVER_MAX_COUNT:]]}

    # ------------------------------------------------------------ Claude sessions

    def observe(self, sessions: list, input_idle_s) -> None:
        """Compare an agent report with the previous one and emit Claude events."""
        now = time.time()
        gap = now - self.last_report
        self.last_report = now
        stuck_s = self.settings["stuck_min"] * 60
        seen = {}
        for s in sessions:
            sid = s.get("id")
            if not sid:
                continue
            status = "idle" if s["status"] == "shell" else s["status"]
            title = s["title"] or s["name"] or "Claude"
            prev = self.sessions.get(sid)
            seen[sid] = {"status": status, "title": title}
            common = {"open_hash": f"#s={sid}", "group": f"claude:{sid}", "claude": True,
                      "input_idle_s": input_idle_s}
            doing = s.get("activity") or ""

            if status == "waiting":
                what = s.get("waiting_for") or "your input"
                head = ("Claude needs your permission" if what == "permission prompt"
                        else "Claude is asking you something" if what == "input needed"
                        else f"Claude is waiting: {what}")
                self.emit("waiting", head, f"{title}\n{doing}".strip(),
                          f"{sid}:waiting:{s.get('status_at')}", **common)

            err_at = s.get("error_at")
            if err_at and now - err_at < ERROR_FRESH_S:
                self.emit("error", "Claude hit an error", f"{title}\n{s.get('error') or ''}".strip(),
                          f"{sid}:error:{err_at}", **common)

            if status == "idle" and prev and prev["status"] in ("busy", "waiting") \
                    and (s.get("chat") or {}).get("count"):
                recent_err = err_at and now - err_at < DONE_AFTER_ERROR_S
                if not recent_err:
                    reply = doing[len("Replied: "):] if doing.startswith("Replied: ") else doing
                    self.emit("done", "Claude finished", f"{title}\n{reply}".strip(),
                              f"{sid}:done:{s.get('status_at')}", **common)

            last_write = s.get("last_write")
            if status == "busy" and last_write and now - last_write > stuck_s:
                mins = int((now - last_write) // 60)
                self.emit("stuck", "Claude looks stuck",
                          f"{title}\nNo progress for {mins} min. Last: {doing or 'unknown'}",
                          f"{sid}:stuck:{s.get('status_at')}", **common)

        # A session that vanished mid-task (crash, killed). Only between two close reports:
        # a long gap means the PC slept or the agent was down, and nothing can be concluded.
        if gap < 60:
            for sid, prev in self.sessions.items():
                if sid not in seen and prev["status"] in ("busy", "waiting"):
                    self.emit("error", "Claude session ended while working", prev["title"],
                              f"{sid}:gone", open_hash=f"#s={sid}", group=f"claude:{sid}",
                              claude=True, input_idle_s=input_idle_s,
                              # Every background job ends like this, so a push here is almost always false.
                              hold="log only: background jobs end this way too")
        self.sessions = seen
