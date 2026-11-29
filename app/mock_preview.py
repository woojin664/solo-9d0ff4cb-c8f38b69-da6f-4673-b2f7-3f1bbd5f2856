"""The sample preview HTTP server.

Standalone on purpose: it is started by the runner in a fresh session so it
outlives the web and manager processes, exactly like a real preview server.

Behaviour that matters for the demo:
  * prints ``PREVIEW_READY <token> <pid>`` on stdout once it listens (the pid
    comes from inside the process, so there is no fork/exec race);
  * prints ``PREVIEW_ERROR <token> <reason>`` and exits when it cannot bind;
  * has a hard ``--expires-at`` deadline and exits by itself when it passes;
  * carries ``--instance-id`` in its argv so the manager can recognise its own
    listener again even after a restart;
  * with ``--fail-mode`` (enabled by the runner only for demo tools) it can
    fail or stall before becoming ready, to demo startup failures from the
    page: ``error`` (print PREVIEW_ERROR and exit 3), ``exit7`` (exit 7 with
    nothing on stdout), ``sigterm`` (die from SIGTERM), ``slow`` (sleep
    ``--slow-seconds`` before listening).
"""
import argparse
import errno
import html
import json
import os
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def human(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m{seconds % 60:02d}s"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, token, started_at, expires_at, label):
        self.token = token
        self.started_at = started_at
        self.expires_at = expires_at
        self.label = label
        super().__init__(addr, handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "PreviewSample/1.0"

    def log_message(self, fmt, *args):  # keep stdout for the ready line only
        sys.stderr.write("[preview] " + (fmt % args) + "\n")

    def _send(self, status, body: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _state(self):
        srv = self.server
        remaining = srv.expires_at - time.time()
        return {
            "ok": True,
            "token": srv.token,
            "label": srv.label,
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "started_at": srv.started_at,
            "expires_at": srv.expires_at,
            "remaining_seconds": round(remaining, 1),
            "now": time.time(),
        }

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            state = self._state()
            body = PAGE.format(
                token=html.escape(state["token"]),
                label=html.escape(state["label"] or "(none)"),
                pid=state["pid"],
                hostname=html.escape(state["hostname"]),
                started=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state["started_at"])),
                expires=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state["expires_at"])),
                remaining=human(state["remaining_seconds"]),
                badge="#16a34a" if state["remaining_seconds"] > 0 else "#dc2626",
            ).encode()
            self._send(200, body, "text/html; charset=utf-8")
        elif path == "/healthz":
            state = self._state()
            status = 200 if state["remaining_seconds"] > 0 else 410
            self._send(status, json.dumps(state).encode(), "application/json")
        elif path == "/api/state":
            self._send(200, json.dumps(self._state()).encode(), "application/json")
        else:
            self._send(404, b"not found\n", "text/plain; charset=utf-8")


PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Preview · {token}</title>
<style>
 body{{font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;
      margin:0;background:#f8fafc;color:#0f172a;display:flex;min-height:100vh;
      align-items:center;justify-content:center}}
 .card{{background:#fff;border:1px solid #e2e8f0;border-radius:16px;padding:40px;
        box-shadow:0 10px 30px rgba(15,23,42,.08);max-width:520px}}
 h1{{margin:0 0 8px;font-size:22px}}
 .t{{display:inline-block;background:{{badge}};color:#fff;border-radius:999px;
     padding:2px 12px;font-size:12px;font-weight:600;letter-spacing:.04em}}
 dl{{display:grid;grid-template-columns:auto 1fr;gap:8px 18px;margin:22px 0 0}}
 dt{{color:#64748b}} dd{{margin:0;font-variant-numeric:tabular-nums}}
 code{{background:#f1f5f9;padding:2px 6px;border-radius:6px}}
</style></head><body><div class="card">
 <div class="t">PREVIEW</div>
 <h1>分支预览样例服务</h1>
 <p style="color:#475569;margin:0">这是一个带到期时间的本地 HTTP 样例。到期后进程自行退出。</p>
 <dl>
  <dt>标签</dt><dd>{label}</dd>
  <dt>令牌</dt><dd><code>{token}</code></dd>
  <dt>PID</dt><dd>{pid}</dd>
  <dt>主机</dt><dd>{hostname}</dd>
  <dt>启动时间</dt><dd>{started}</dd>
  <dt>到期时间</dt><dd>{expires}</dd>
  <dt>剩余</dt><dd>{remaining}</dd>
 </dl>
</div></body></html>
"""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--expires-at", type=float, required=True)
    parser.add_argument("--ttl", type=float, default=0.0)
    parser.add_argument("--label", default="")
    parser.add_argument("--instance-id", default="")
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--fail-mode", default="", choices=("", "error", "exit7",
                                                            "sigterm", "slow"))
    parser.add_argument("--slow-seconds", type=float, default=4.0)
    args = parser.parse_args(argv)

    started_at = time.time()
    expires_at = args.expires_at if args.expires_at > 0 else started_at + args.ttl

    # Demo-only startup failures, so the page can show how a failed start is
    # reported.  The runner only forwards --fail-mode when demo tools are on.
    if args.fail_mode == "error":
        print(f"PREVIEW_ERROR {args.token} demo startup error: the sample "
              f"refused to start", flush=True)
        return 3
    if args.fail_mode == "exit7":
        print("demo: exiting before listening, no error line", flush=True)
        return 7
    if args.fail_mode == "sigterm":
        os.kill(os.getpid(), signal.SIGTERM)
        return 128 + signal.SIGTERM
    if args.fail_mode == "slow":
        time.sleep(max(0.0, args.slow_seconds))

    # Bind before saying PREVIEW_READY so a lost bind race is reported to the
    # platform instead of looking like a healthy preview.
    server = None
    for attempt in range(3):
        try:
            server = Server((args.bind, args.port), Handler, args.token,
                            started_at, expires_at, args.label)
            break
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE and attempt < 2:
                time.sleep(0.2)
                continue
            reason = "port already in use" if exc.errno == errno.EADDRINUSE else str(exc)
            print(f"PREVIEW_ERROR {args.token} {reason}", flush=True)
            return 3
    if server is None:
        print(f"PREVIEW_ERROR {args.token} could not bind", flush=True)
        return 3

    # Whoever started us may exit at any moment; ignore SIGHUP so the preview
    # is never killed as a side effect of its parent going away.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    stopping = threading.Event()

    def on_term(_signum, _frame):
        stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    def deadline_thread():
        while not stopping.is_set():
            left = expires_at - time.time()
            if left <= 0:
                stopping.set()
                try:
                    server.shutdown()
                except Exception:
                    pass
                return
            stopping.wait(min(left, 1.0))

    threading.Thread(target=deadline_thread, daemon=True).start()

    print(f"PREVIEW_READY {args.token} {os.getpid()}", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        print(f"PREVIEW_CLOSED {args.token} {os.getpid()}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
