#!/usr/bin/env python3
"""Prefer the existing LAN SSH alias, then exec one supervised SSH tunnel.

Example:
    preferred_ssh_tunnel.py --local-forward 127.0.0.1:39803:127.0.0.1:39796
    preferred_ssh_tunnel.py --target laptop --lan-interface en0 -L 127.0.0.1:39804:127.0.0.1:39796

The LaunchAgent remains responsible for restarting disconnected tunnels. Route
selection happens once per launch; this script never sends or retries inference.
"""

import argparse
import ipaddress
import os
import re
import subprocess
import sys


SSH = "/usr/bin/ssh"
ROUTES = {
    "pc": ("alex-pc-lan", "desktop-repof1h"),
    "laptop": ("alex-laptop-lan", "desktop-37okopa"),
}
PROBE_TIMEOUT_SECONDS = 4.0
COMMON_OPTIONS = [
    "-T",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectionAttempts=1",
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
]
FORWARD_PATTERN = re.compile(
    r"(?P<bind>\[[^\[\]\s]+\]|[^:\[\]\s]+):"
    r"(?P<local_port>[0-9]+):"
    r"(?P<host>\[[^\[\]\s]+\]|[^:\[\]\s]+):"
    r"(?P<remote_port>[0-9]+)"
)


def loopback_forward(value):
    """Accept only explicit numeric loopback binds and TCP forward syntax."""
    match = FORWARD_PATTERN.fullmatch(value)
    if match is None:
        raise argparse.ArgumentTypeError(
            "use loopback_address:local_port:destination:destination_port"
        )
    try:
        bind = ipaddress.ip_address(match["bind"].strip("[]"))
    except ValueError:
        raise argparse.ArgumentTypeError("bind must be a numeric loopback address") from None
    if not bind.is_loopback:
        raise argparse.ArgumentTypeError("bind must be a numeric loopback address")
    for field in ("local_port", "remote_port"):
        if not 1 <= int(match[field]) <= 65535:
            raise argparse.ArgumentTypeError("forward ports must be between 1 and 65535")
    return value


def select_route(target="pc", lan_options=()):
    """Perform one bounded authenticated LAN check without printing diagnostics."""
    preferred, fallback = ROUTES[target]
    command = [
        SSH,
        *COMMON_OPTIONS,
        *lan_options,
        "-o", "ConnectTimeout=2",
        "-o", "ClearAllForwardings=yes",
        preferred,
        "exit",
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return fallback
    return preferred if result.returncode == 0 else fallback


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target", choices=ROUTES, default="pc",
        help="use the selected machine's paired LAN and fallback aliases (default: pc)",
    )
    parser.add_argument(
        "--lan-interface", metavar="IFACE",
        help="bind native SSH to this interface for the LAN alias only",
    )
    parser.add_argument(
        "--local-forward", "-L", action="append", type=loopback_forward, default=[],
        metavar="LOOPBACK:PORT:DESTINATION:PORT",
        help="TCP forward with an explicit numeric loopback bind; repeatable",
    )
    parser.add_argument(
        "--check-only", action="store_true",
        help="print only the selected SSH alias, without opening a tunnel",
    )
    args = parser.parse_args(argv)
    if not args.check_only and not args.local_forward:
        parser.error("at least one --local-forward is required")

    # A fallback alias may depend on its configured ProxyCommand.
    lan_options = ["-o", "ProxyCommand=none", "-B", args.lan_interface] if args.lan_interface else []
    route = select_route(args.target, lan_options)
    if args.check_only:
        print(route)
        return 0

    command = [
        SSH,
        "-N",
        *COMMON_OPTIONS,
        "-o", "ConnectTimeout=10",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
        "-o", "GatewayPorts=no",
    ]
    if route == ROUTES[args.target][0]:
        command.extend(lan_options)
    for forward in args.local_forward:
        command.extend(["-L", forward])
    command.append(route)
    os.execv(SSH, command)
    return 0


if __name__ == "__main__":
    sys.exit(main())
