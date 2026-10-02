"""Find the PC's current IP from its MAC addresses, so the PC can keep a dynamic DHCP address.

Candidate IPs, most trusted first:
  1. the IP the PC agent reports for its own NICs (only while the agent is reporting),
  2. the Pi's neighbour (ARP) table,
  3. the last IP that was verified, saved across restarts.

A ping only counts if the neighbour table then shows one of the PC's MACs for that IP.
So a different device that inherited the PC's old DHCP address never reads as "PC is on".

When no candidate answers, a sweep sends one empty UDP datagram to every host in the subnet.
The kernel ARPs each address, and the PC's entry appears in the neighbour table. The sweep only
needs ARP replies, which the PC's NIC answers even while asleep (ARP offload).
"""
import ipaddress
import json
import re
import socket
import subprocess
import time
from pathlib import Path

# Lower is fresher. Entries without a MAC (INCOMPLETE, FAILED) are skipped.
STATE_RANK = {"PERMANENT": 0, "REACHABLE": 0, "DELAY": 1, "PROBE": 1, "STALE": 2}


def norm_mac(mac: str) -> str:
    return re.sub(r"[^0-9a-f]", "", mac.lower())


def neighbours() -> dict:
    """ip -> (normalised mac, freshness rank), from the kernel neighbour table."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "neigh", "show"], capture_output=True,
                             text=True, timeout=3).stdout
        entries = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    table = {}
    for e in entries:
        if "lladdr" in e:
            rank = min((STATE_RANK.get(s, 3) for s in e.get("state", [])), default=3)
            table[e["dst"]] = (norm_mac(e["lladdr"]), rank)
    return table


def ping_ms(ip: str):
    t = time.monotonic()
    r = subprocess.run(["ping", "-c1", "-W1", ip], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    return round((time.monotonic() - t) * 1000) if r.returncode == 0 else None


class Locator:
    def __init__(self, macs, subnet: str, state_file: Path, hint: str = ""):
        self.macs = [norm_mac(m) for m in macs if m.strip()]   # first = preferred (wired)
        self.subnet = ipaddress.ip_network(subnet, strict=False)
        self.state_file = state_file
        self.ip = self._load() or hint or None   # last verified IP
        self.agent_ip = None                     # set by the server while the agent reports
        self.last_sweep = -1e9

    def _load(self):
        try:
            return json.loads(self.state_file.read_text())["ip"]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _remember(self, ip: str) -> None:
        if ip == self.ip:
            return
        print(f"PC address is now {ip} (was {self.ip})", flush=True)
        self.ip = ip
        try:
            self.state_file.write_text(json.dumps({"ip": ip, "at": time.time()}))
        except OSError:
            pass

    def candidates(self) -> list:
        table = neighbours()
        in_table = sorted((rank, self.macs.index(mac), ip)
                          for ip, (mac, rank) in table.items() if mac in self.macs)
        out = []
        for ip in [self.agent_ip, *(ip for *_, ip in in_table), self.ip]:
            if ip and ip not in out:
                out.append(ip)
        return out[:3]

    def owned(self, ip: str) -> bool:
        entry = neighbours().get(ip)
        return entry is not None and entry[0] in self.macs

    def sweep(self, min_interval: float) -> bool:
        if time.monotonic() - self.last_sweep < min_interval:
            return False
        self.last_sweep = time.monotonic()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            for host in self.subnet.hosts():
                try:
                    s.sendto(b"", (str(host), 9))
                except OSError:
                    pass
        time.sleep(1.5)   # ARP replies arrive within milliseconds on a LAN
        return True

    def find(self, pool, sweep_interval: float):
        """Return (ip, ping_ms). ping_ms is None when the PC doesn't answer. ip is then the best guess."""
        for attempt in range(2):
            cands = self.candidates()
            for ip, ms in zip(cands, pool.map(ping_ms, cands)):
                if ms is not None and self.owned(ip):
                    self._remember(ip)
                    return ip, ms
            if attempt == 0 and not self.sweep(sweep_interval):
                break
        return self.ip, None
