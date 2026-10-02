"""Vaultwarden backup status for the page card and phone alerts.

Reads the JSON files in /var/lib/vaultwarden-backup/ (see D:\\projekty\\vaultwarden):
  status.json   written by the Pi's daily backup (backup.sh)
  pc-pull.json  written by the PC after it copied the backups off the Pi (Pull-Backups.ps1)
  update.json   written by the daily release check (check-update.sh)
Read-only: pc-waker needs no extra rights. If the folder doesn't exist, the card stays hidden.
"""
import json
import re
import time
from datetime import datetime
from pathlib import Path

DIR = Path("/var/lib/vaultwarden-backup")
PI_STALE_H = 48       # "a backup older than 2 days" (Filip's threshold)
COPY_STALE_H = 72     # off-Pi copy: the PC may be off over a weekend
CHECK_EVERY_S = 600
NAME = re.compile(r"vaultwarden_(\d{4}-\d{2}-\d{2})_(\d{6})_")


def _load(name):
    try:
        return json.loads((DIR / name).read_text(encoding="utf-8-sig"))   # -sig: tolerate a Windows BOM
    except (OSError, ValueError):
        return None


def _ago(seconds):
    h = seconds / 3600
    return f"{seconds / 60:.0f} min ago" if h < 1 else f"{h:.0f} h ago" if h < 48 else f"{h / 24:.1f} days ago"


def read():
    if not DIR.is_dir():
        return None
    now = time.time()
    st, pc, up = _load("status.json"), _load("pc-pull.json"), _load("update.json")
    level, summary, lines, problems = "ok", "", [], []

    if not st or not st.get("last_attempt"):
        level, summary = "warn", "No backup yet"
    else:
        last_ok = st.get("last_success")
        age_ok = now - last_ok if last_ok else None
        if not st.get("ok"):
            level, summary = "bad", "Last backup FAILED"
            problems.append(f"Error: {st.get('message', '?')}")
        elif age_ok is None or age_ok > PI_STALE_H * 3600:
            level, summary = "bad", "Backup is too old"
        else:
            summary = f"Backed up {_ago(age_ok)}"
        lines.append(f"Pi: last good backup {_ago(age_ok) if age_ok else 'never'}, {st.get('pi_copies', 0)} copies kept")
        if st.get("ciphers") is not None:
            lines.append(f"Vault: {st.get('ciphers')} items, {st.get('users')} account(s), Vaultwarden {st.get('vw_version', '?')}")

    copy_age = None
    m = NAME.match((pc or {}).get("newest") or "")
    if m:
        copy_age = now - datetime.strptime(m[1] + m[2], "%Y-%m-%d%H%M%S").timestamp()
    if copy_age is None:
        lines.append("PC copy: none yet")
        if level == "ok" and st and st.get("ok"):
            level = "warn"
            summary += " · no PC copy yet"
    else:
        lines.append(f"PC copy: newest is from {_ago(copy_age)} ({pc.get('count', '?')} on D:), "
                     f"Google Drive: {pc.get('cloud', '?')}; last pull {_ago(now - pc.get('at', now))}")
        if copy_age > COPY_STALE_H * 3600 and level == "ok":
            level = "warn"
            summary += " · PC copy is old"

    if up and up.get("latest") and up.get("latest") != up.get("current"):
        sec = " (security fix)" if up.get("security") else ""
        lines.append(f"Update available: {up['current']} → {up['latest']}{sec}. Run: sudo vw update {up['latest']}")
        if level == "ok":
            level = "warn"
        summary += f" · update {up['latest']}{sec}"
    elif up:
        lines.append(f"Vaultwarden {up.get('current')} is the latest release")

    return {"level": level, "summary": summary, "lines": problems + lines,
            "copy_age_s": copy_age, "update": up}


def alerts(v):
    """(kind, title, body, dedupe key) for problems. Keys include the day, so a problem that
    persists is repeated once a day rather than on every check."""
    if not v:
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    st = _load("status.json") or {}
    out = []
    if st.get("last_attempt") and not st.get("ok"):
        out.append(("error", "Vault backup FAILED", st.get("message", ""), f"vault:failed:{st['last_attempt']}"))
    last_ok = st.get("last_success")
    if st.get("ok") and last_ok and time.time() - last_ok > PI_STALE_H * 3600:
        out.append(("error", "Vault backup is too old", f"Last good backup {_ago(time.time() - last_ok)}.",
                    f"vault:stale:{last_ok}:{today}"))
    if v.get("copy_age_s") and v["copy_age_s"] > COPY_STALE_H * 3600:
        out.append(("warn", "Vault: no recent copy on the PC",
                    f"Newest off-Pi copy is from {_ago(v['copy_age_s'])}. Is the PC's pull task running?",
                    f"vault:offsite:{today}"))
    up = v.get("update") or {}
    if up.get("latest") and up.get("latest") != up.get("current"):
        sec = " (security fix)" if up.get("security") else ""
        out.append(("update", f"Vaultwarden {up['latest']} released{sec}",
                    f"Update with: sudo vw update {up['latest']}", f"vault:update:{up['latest']}"))
    return out


def watch(notifier):
    """Background thread: turn problems into phone notifications."""
    while True:
        try:
            for kind, title, body, key in alerts(read()):
                notifier.emit(kind, title, body, key, open_hash="#vault", group="vault")
        except Exception as e:     # never let a bad file kill the thread
            print(f"vault_status: {e}", flush=True)
        time.sleep(CHECK_EVERY_S)
