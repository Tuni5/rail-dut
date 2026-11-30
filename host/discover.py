"""Find the scope on the LAN by its IP, two ways at once:
- every address of the PC's own /24 subnets (and of the configured default address) is tried on the SCPI
  port; whoever accepts is asked *IDN?. An R&S RTM answers on 5025 (raw SCPI socket). No NI-MAX needed.
- a call on the cable: mDNS (LXI instruments announce _lxi/_scpi-raw/_vxi-11 services, answers come back
  by multicast) and a VXI-11 portmapper broadcast. These also find a scope whose IP is in another subnet
  than the PC's. Such a scope cannot be connected (nothing routes between the subnets), but its IP is
  reported so one side can be changed. Whether the RTM2034 answers either call is not verified."""
from __future__ import annotations

import ipaddress
import random
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

SCPI_PORT = 5025
CONNECT_TIMEOUT_S = 0.4
IDN_TIMEOUT_S = 1.5


def local_ipv4() -> list[str]:
    """The PC's own IPv4 addresses (all interfaces), without loopback and link-local."""
    found = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    try:                                   # the address of the default route, if not listed above
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ip for ip in found
                  if not ipaddress.ip_address(ip).is_loopback and not ipaddress.ip_address(ip).is_link_local)


def subnets(extra: list[str] | None = None) -> list[ipaddress.IPv4Network]:
    """/24 around every own address, plus given subnets or addresses (e.g. "192.168.77.0/24", "192.168.77.1")."""
    nets = []
    for item in local_ipv4() + [x for x in (extra or []) if x]:
        item = item.strip()
        try:
            net = (ipaddress.ip_network(item, strict=False) if "/" in item
                   else ipaddress.ip_network(f"{item}/24", strict=False))
        except ValueError:
            continue
        if net.num_addresses > 1024:       # a /16 would take minutes: only /22 and smaller
            continue
        if net not in nets:
            nets.append(net)
    return nets


def _open(ip: str) -> str | None:
    try:
        with socket.create_connection((ip, SCPI_PORT), timeout=CONNECT_TIMEOUT_S):
            return ip
    except OSError:
        return None


def _idn(ip: str) -> str:
    try:
        with socket.create_connection((ip, SCPI_PORT), timeout=IDN_TIMEOUT_S) as s:
            s.settimeout(IDN_TIMEOUT_S)
            s.sendall(b"*IDN?\n")
            data = b""
            while not data.endswith(b"\n") and len(data) < 512:
                chunk = s.recv(512)
                if not chunk:
                    break
                data += chunk
            return data.decode(errors="replace").strip()
    except OSError:
        return ""


# ---- call on the cable ------------------------------------------------------------------------
MDNS_GROUP, MDNS_PORT = "224.0.0.251", 5353
MDNS_SERVICES = ["_lxi._tcp.local", "_scpi-raw._tcp.local", "_vxi-11._tcp.local"]
CALL_LISTEN_S = 2.0
PORTMAP_PORT, PORTMAP_PROG, VXI11_CORE = 111, 100000, 395183


def _dns_name(name: str) -> bytes:
    return b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"


def _mdns_query() -> bytes:
    q = struct.pack(">6H", 0, 0, len(MDNS_SERVICES), 0, 0, 0)
    return q + b"".join(_dns_name(n) + struct.pack(">HH", 12, 1) for n in MDNS_SERVICES)   # PTR, IN


def _read_name(data: bytes, i: int) -> tuple[str, int]:
    parts, end, hops = [], None, 0
    while i < len(data) and hops < 20:
        n = data[i]
        if n == 0:
            i += 1
            break
        if n & 0xC0 == 0xC0:                 # compression pointer
            if end is None:
                end = i + 2
            i, hops = ((n & 0x3F) << 8) | data[i + 1], hops + 1
            continue
        parts.append(data[i + 1:i + 1 + n].decode(errors="replace"))
        i += 1 + n
    return ".".join(parts), (end if end is not None else i)


def _mdns_names(data: bytes) -> list[str]:
    """Instance names of our services in an mDNS answer ("RTM2034-101580._lxi._tcp.local")."""
    try:
        flags, qd, an, ns, ar = struct.unpack(">5H", data[2:12])
        if not flags & 0x8000:
            return []
        i = 12
        for _ in range(qd):
            _, i = _read_name(data, i)
            i += 4
        names = []
        for _ in range(an + ns + ar):
            name, i = _read_name(data, i)
            rtype, _, _, rdlen = struct.unpack(">HHIH", data[i:i + 10])
            i += 10
            if rtype == 12 and name in MDNS_SERVICES:
                names.append(_read_name(data, i)[0])
            i += rdlen
        return names
    except (struct.error, IndexError):
        return []


def _portmap_call(xid: int) -> bytes:
    # RPC call: portmapper v2 GETPORT(VXI-11 core, v1, TCP)
    return struct.pack(">10I", xid, 0, 2, PORTMAP_PROG, 2, 3, 0, 0, 0, 0) + struct.pack(">4I", VXI11_CORE, 1, 6, 0)


def call_on_cable(own: list[str]) -> dict[str, str]:
    """{ip: how it answered} from mDNS and the VXI-11 broadcast, sent out of every own interface."""
    answers: dict[str, str] = {}
    lock = threading.Lock()

    def note(ip, what):
        with lock:
            if ip not in own:
                answers[ip] = answers.get(ip) or what

    socks = []
    try:                                     # mDNS: answers to port 5353 come back by multicast
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rx.bind(("", MDNS_PORT))
        for ip in own or ["0.0.0.0"]:
            try:
                rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                              socket.inet_aton(MDNS_GROUP) + socket.inet_aton(ip))
            except OSError:
                pass
        rx.settimeout(0.2)
        for ip in own:
            try:
                rx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                rx.sendto(_mdns_query(), (MDNS_GROUP, MDNS_PORT))
            except OSError:
                pass
        socks.append(("mdns", rx))
    except OSError:
        pass
    xid = random.getrandbits(31)
    for ip in own:                           # VXI-11: limited broadcast out of each interface
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((ip, 0))
            s.settimeout(0.2)
            s.sendto(_portmap_call(xid), ("255.255.255.255", PORTMAP_PORT))
            socks.append(("vxi", s))
        except OSError:
            pass

    def listen(kind, s):
        t_end = time.time() + CALL_LISTEN_S
        while time.time() < t_end:
            try:
                data, (ip, _) = s.recvfrom(4096)
            except OSError:
                continue
            if kind == "mdns":
                for name in _mdns_names(data):
                    note(ip, f"mDNS {name.split('._')[0]}")
            elif len(data) >= 28 and struct.unpack(">I", data[:4])[0] == xid:
                port = struct.unpack(">I", data[24:28])[0]
                if port:
                    note(ip, "VXI-11")

    threads = [threading.Thread(target=listen, args=k, daemon=True) for k in socks]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for _, s in socks:
        s.close()
    return answers


def scan(extra: list[str] | None = None) -> dict:
    """{subnets, own, found: [{ip, identity, resource, rtm, reachable, via}]}, the reachable RTMs first."""
    nets = subnets(extra)
    own = local_ipv4()
    hosts = [str(h) for net in nets for h in net.hosts() if str(h) not in own]
    called: dict[str, str] = {}
    caller = threading.Thread(target=lambda: called.update(call_on_cable(own)), daemon=True)
    caller.start()
    with ThreadPoolExecutor(max_workers=128) as pool:
        open_ips = [ip for ip in pool.map(_open, hosts) if ip]
        caller.join()
        extra_ips = [ip for ip in called if ip not in open_ips]
        open_ips += [ip for ip, ok in zip(extra_ips, pool.map(_open, extra_ips)) if ok]
        idns = list(pool.map(_idn, open_ips))
    found = [{"ip": ip, "identity": idn, "resource": f"TCPIP0::{ip}::{SCPI_PORT}::SOCKET",
              "rtm": "RTM" in idn.upper(), "reachable": True, "via": called.get(ip, "port 5025")}
             for ip, idn in zip(open_ips, idns)]
    for ip, via in called.items():           # answered the call, but no connection: another subnet
        if ip not in open_ips:
            found.append({"ip": ip, "identity": "", "resource": f"TCPIP0::{ip}::{SCPI_PORT}::SOCKET",
                          "rtm": "RTM" in via.upper(), "reachable": False, "via": via})
    found.sort(key=lambda d: (not d["reachable"], not d["rtm"], ipaddress.ip_address(d["ip"])))
    return {"subnets": [str(n) for n in nets], "own": own, "found": found}


if __name__ == "__main__":
    import json
    import sys
    print(json.dumps(scan(sys.argv[1:]), indent=2))
