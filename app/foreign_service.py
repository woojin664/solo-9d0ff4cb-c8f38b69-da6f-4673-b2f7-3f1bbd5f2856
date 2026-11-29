#!/usr/bin/env python3
"""Demo-only "foreign" listener used by the page's "simulate port stolen" button.

It is a separate process/container, outside the platform's lifecycle: the page
asks it to bind a port that a preview is about to release, so we can show that
the platform keeps the new occupant and marks the old preview exited instead of
killing or re-assigning the port.
"""
import json
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PORT = int(os.environ.get("FOREIGN_PORT", "18080"))
HOST = os.environ.get("FOREIGN_HOST", "0.0.0.0")

held = {}  # port -> socket
lock = threading.Lock()


def occupy(port):
    with lock:
        if port in held:
            return {"ok": True, "port": port, "pid": os.getpid(), "already": True}
        # The old preview is still shutting down: keep trying until it lets go.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((HOST, port))
                sock.listen(8)
                break
            except OSError:
                sock.close()
                time.sleep(0.1)
        else:
            return {"ok": False, "error": f"port {port} was not released in time"}
        threading.Thread(target=_accept_loop, args=(sock,), daemon=True).start()
        held[port] = sock
        print(f"foreign: occupying port {port} pid={os.getpid()}", flush=True)
        return {"ok": True, "port": port, "pid": os.getpid()}


def _accept_loop(sock):
    text = b"This port is held by a foreign process, not by the platform.\n"
    body = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: " + str(len(text)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + text)
    while True:
        try:
            conn, _ = sock.accept()
        except OSError:
            return
        with conn:
            try:
                conn.recv(4096)
                conn.sendall(body)
            except OSError:
                pass


def release(port):
    with lock:
        sock = held.pop(port, None)
    if sock is None:
        return {"ok": True, "port": port, "released": False}
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
    print(f"foreign: released port {port}", flush=True)
    return {"ok": True, "port": port, "released": True}


class Handler:
    pass


def http_server():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        server_version = "ForeignDemo/1.0"

        def log_message(self, fmt, *args):
            sys.stderr.write("[foreign] " + (fmt % args) + "\n")

        def _send(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                self._send({"ok": True, "pid": os.getpid(),
                            "held": sorted(held)})
            else:
                self._send({"error": "not found"}, 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            try:
                port = int(body.get("port"))
            except (TypeError, ValueError):
                self._send({"error": "bad port"}, 400)
                return
            if not (1 <= port <= 65535):
                self._send({"error": "bad port"}, 400)
                return
            if self.path == "/occupy":
                self._send(occupy(port))
            elif self.path == "/release":
                self._send(release(port))
            else:
                self._send({"error": "not found"}, 404)

    server = ThreadingHTTPServer((HOST, PORT), H, bind_and_activate=True)
    server.daemon_threads = True
    print(f"foreign: control on http://{HOST}:{PORT}", flush=True)
    server.serve_forever(poll_interval=0.25)


def main() -> int:
    try:
        http_server()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
