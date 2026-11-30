"""Launch the packaged HeatShield demo with local state."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import ipaddress
import os
from pathlib import Path
import socket
import sys

from local_qr import write_qr_svg

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_LAN = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))


def detect_private_lan_ip() -> ipaddress.IPv4Address | None:
    """Detect the primary private IPv4 address without sending external packets."""
    candidates: list[ipaddress.IPv4Address] = []
    for probe_host in ("192.168.255.254", "10.255.255.254", "172.31.255.254"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe_host, 9))
                addr = ipaddress.IPv4Address(sock.getsockname()[0])
                if any(addr in net for net in PRIVATE_LAN) and not addr.is_loopback:
                    return addr
        except OSError:
            continue
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = ipaddress.IPv4Address(info[4][0])
            if any(addr in net for net in PRIVATE_LAN) and not addr.is_loopback:
                candidates.append(addr)
    except OSError:
        pass
    return candidates[0] if candidates else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Start the packaged HeatShield demo")
    parser.add_argument("--port", type=int, default=18176)
    parser.add_argument("--lan", action="store_true",
                        help="Automatically detect this computer's private LAN IPv4 address for mobile QR access")
    parser.add_argument("--lan-address", type=ipaddress.IPv4Address,
                        help="Explicit private LAN IPv4 address of this computer")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")

    lan_ip = args.lan_address
    if lan_ip is None and args.lan:
        lan_ip = detect_private_lan_ip()
        if lan_ip is None:
            print("Warning: could not auto-detect a private LAN IPv4 address; starting on 127.0.0.1 only.",
                  file=sys.stderr, flush=True)
    if lan_ip and not any(lan_ip in network for network in PRIVATE_LAN):
        parser.error("--lan-address must be a private IPv4 address of this computer")

    state = ROOT.parent / ".heatshield-e11-state"
    logs = state / "logs"
    os.environ.update({
        "HEATSHIELD_PROFILE": "public_baseline_v1",
        "HEATSHIELD_ROOT": str(ROOT),
        "HEATSHIELD_RUNTIME_DATA_DIR": str(state),
        "HEATSHIELD_RUNTIME_LOG_DIR": str(logs),
        "HEATSHIELD_PORT": str(args.port),
        "HEATSHIELD_LAN_IP": str(lan_ip or ""),
        "HEATSHIELD_STORAGE": "local",
    })
    sys.path.insert(0, str(ROOT))
    try:
        import uvicorn
        from app.backend.main import app
    except ModuleNotFoundError as exc:
        parser.exit(1, f"Missing runtime dependency {exc.name!r}. Install requirements-runtime.txt first.\n")

    with ExitStack() as stack:
        addresses = ["127.0.0.1"]
        if lan_ip:
            addresses.append(str(lan_ip))
        listeners = []
        for address in addresses:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind((address, args.port))
            except OSError as exc:
                parser.exit(1, f"Cannot bind {address}:{args.port}: {exc}\n")
            listeners.append(listener)

        if lan_ip:
            logs.mkdir(parents=True, exist_ok=True)
            write_qr_svg(f"http://{lan_ip}:{args.port}/worker/",
                         logs / "latest_lan_worker_qr.svg")
            print(f"LAN Worker : http://{lan_ip}:{args.port}/worker/", flush=True)
            print(f"Mobile QR  : http://127.0.0.1:{args.port}/connect/", flush=True)
        print(f"Supervisor : http://127.0.0.1:{args.port}/supervisor/", flush=True)
        print(f"Worker     : http://127.0.0.1:{args.port}/worker/", flush=True)
        print(f"Demo Entry : http://127.0.0.1:{args.port}/demo/", flush=True)
        uvicorn.Server(uvicorn.Config(app, port=args.port)).run(sockets=listeners)


if __name__ == "__main__":
    main()
