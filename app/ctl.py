#!/usr/bin/env python3
"""Small command-line client for the supervisor control socket.

    python /app/ctl.py restart-manager
    python /app/ctl.py status

Inside the container this is the equivalent of the page's
"重启管理进程" button.
"""
import json
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402

CONTROL_SOCKET = config.CONTROL_SOCKET


def call(cmd: str):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(20)
    try:
        sock.connect(CONTROL_SOCKET)
        sock.sendall(json.dumps({"cmd": cmd}).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    finally:
        sock.close()
    return json.loads(buf.decode() or "{}")


def main(argv) -> int:
    if len(argv) != 2 or argv[1] not in ("restart-manager", "status"):
        print("usage: ctl.py restart-manager|status", file=sys.stderr)
        return 2
    reply = call(argv[1])
    print(json.dumps(reply, ensure_ascii=False, indent=2))
    return 0 if reply.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
