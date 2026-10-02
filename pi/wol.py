"""Wake-on-LAN magic packet sender (stdlib only)."""
import re
import socket


def magic_packet(mac: str) -> bytes:
    digits = re.sub(r"[^0-9A-Fa-f]", "", mac)
    if len(digits) != 12:
        raise ValueError(f"bad MAC address: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(digits) * 16


def send(mac: str, broadcast: str, source_ip: str = "", port: int = 9, repeat: int = 3) -> None:
    """Broadcast the magic packet. `source_ip` pins the outgoing interface,
    which matters on a host with several NICs in the same subnet."""
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if source_ip:
            s.bind((source_ip, 0))
        for _ in range(repeat):
            s.sendto(packet, (broadcast, port))


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Send a Wake-on-LAN magic packet")
    p.add_argument("mac")
    p.add_argument("--broadcast", default="255.255.255.255")
    p.add_argument("--source-ip", default="")
    a = p.parse_args()
    send(a.mac, a.broadcast, a.source_ip)
    print(f"magic packet sent to {a.mac} via {a.broadcast}")
