#!/usr/bin/env python3
"""Preview runner: the only process that starts preview processes.

It listens on a Unix socket in the shared data volume.  The web and manager
processes talk to it instead of forking children themselves, because the runner
(a) is started with ``PR_SET_CHILD_SUBREAPER`` so every preview stays reachable
and reaped, and (b) can be restarted without touching previews it already
started (they run in their own sessions).

Protocol: one JSON object per line in, one JSON object per line out::

    {"cmd": "START", "args": {"port": 20000, "token": "...", ...}}
    {"cmd": "READY", "args": {"pid": 1234}}
    {"cmd": "PING",  "args": {}}
    {"cmd": "KILL",  "args": {"pid": 1234}}     # demo tool, opt-in
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import procs  # noqa: E402
from store import Store, now  # noqa: E402

try:
    import ctypes

    _libc = ctypes.CDLL(None, use_errno=True) if sys.platform.startswith("linux") else None
except Exception:  # pragma: no cover
    _libc = None

PR_SET_CHILD_SUBREAPER = 36


def become_subreaper() -> bool:
    if _libc is None:
        return False
    try:
        return _libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except Exception:
        return False


class Runner:
    def __init__(self, store: Store):
        self.store = store
        self.children = {}  # pid -> Popen
        self.lock = threading.Lock()
        self.running = True
        self.identity = f"runner-{socket.gethostname()}-{os.getpid()}"
        signal.signal(signal.SIGCHLD, lambda *_: self._reap())
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)

    def _on_stop(self, *_):
        # Previews are deliberately left running: they have their own session
        # and their own hard deadline, and the manager keeps tracking them.
        self.running = False

    def _reap(self):
        with self.lock:
            for pid in list(self.children):
                if self.children[pid].poll() is not None:
                    self.children.pop(pid, None)
        # Reap any other child.  Previews are never our children (they are
        # re-parented to us only after their Popen wrapper exits), so this only
        # consumes zombies; it can never steal a preview's exit status.
        while True:
            try:
                pid, _status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break

    # -- preview lifecycle ---------------------------------------------------
    def start(self, args: dict) -> dict:
        port = int(args["port"])
        argv = [
            sys.executable, "-I", config.MOCK_PREVIEW,
            "--port", str(port),
            "--token", str(args["token"]),
            "--expires-at", f"{float(args['expires_at']):.3f}",
            "--ttl", f"{float(args.get('ttl') or 0):.3f}",
            "--label", str(args.get("label") or ""),
            "--instance-id", str(args.get("instance_id") or ""),
            "--bind", config.HOST,
        ]
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        try:
            popen = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # survives runner/web/manager restarts
                close_fds=True,
                env=env,
                cwd="/",
            )
        except OSError as exc:
            return {"ok": False, "error": f"spawn failed: {exc}"}
        info = procs.read_pid_info(popen.pid)
        with self.lock:
            self.children[popen.pid] = popen
        return {"ok": True, "pid": popen.pid,
                "pid_start": info.starttime if info else None,
                "identity": self.identity}

    def wait_ready(self, pid: int, timeout: float) -> dict:
        with self.lock:
            popen = self.children.get(pid)
        if popen is None:
            return {"ok": False, "error": "unknown child"}
        fd = popen.stdout.fileno()
        os.set_blocking(fd, False)
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                chunk = None
            except OSError:
                chunk = b""
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", "replace").strip()
                    if text.startswith("PREVIEW_READY"):
                        parts = text.split()
                        try:
                            ready_pid = int(parts[2])
                        except (IndexError, ValueError):
                            ready_pid = pid
                        info = procs.read_pid_info(ready_pid)
                        self._close_stdout(popen)
                        return {"ok": True, "pid": ready_pid,
                                "pid_start": info.starttime if info else None}
                    if text.startswith("PREVIEW_ERROR"):
                        self._close_stdout(popen)
                        return {"ok": False, "error": text}
            elif chunk == b"":
                rc = popen.poll()
                if rc is not None:
                    self._close_stdout(popen)
                    return {"ok": False, "error": f"exited with {rc}"}
                time.sleep(0.05)
            else:
                time.sleep(0.02)
        self._close_stdout(popen)
        return {"ok": False, "error": "timeout waiting for ready line"}

    @staticmethod
    def _close_stdout(popen):
        try:
            os.set_blocking(popen.stdout.fileno(), True)
        except OSError:
            pass
        try:
            popen.stdout.close()
        except OSError:
            pass

    # -- server --------------------------------------------------------------
    def serve(self, sock: socket.socket):
        sock.settimeout(1.0)
        while self.running:
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
            self._reap()

    def _handle(self, conn: socket.socket):
        with conn:
            try:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if not data.strip():
                    return
                request = json.loads(data.decode("utf-8"))
                reply = self._dispatch(request)
            except Exception as exc:  # never take the runner down
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass

    def _dispatch(self, request: dict) -> dict:
        cmd = request.get("cmd")
        args = request.get("args") or {}
        if cmd == "PING":
            return {"ok": True, "pid": os.getpid(), "identity": self.identity,
                    "children": len(self.children)}
        if cmd == "START":
            return self.start(args)
        if cmd == "READY":
            return self.wait_ready(int(args["pid"]),
                                   config.RUNNER_START_TIMEOUT_SECONDS)
        if cmd == "KILL" and config.ENABLE_DEMO_TOOLS:
            # Demo only: simulate a preview process crashing out-of-band.
            pid = int(args["pid"])
            info = procs.read_pid_info(pid)
            if info is None or not info.alive:
                return {"ok": False, "error": "process already gone"}
            if config.MOCK_PREVIEW not in info.cmdline:
                return {"ok": False, "error": "refusing to kill a non-preview process"}
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "killed": pid}
        return {"ok": False, "error": f"unknown command {cmd!r}"}


def main() -> int:
    store = Store(config.DB_PATH)
    os.makedirs(os.path.dirname(config.RUNNER_SOCKET), exist_ok=True)
    try:
        os.unlink(config.RUNNER_SOCKET)
    except FileNotFoundError:
        pass
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(config.RUNNER_SOCKET)
    os.chmod(config.RUNNER_SOCKET, 0o666)
    sock.listen(64)
    runner = Runner(store)
    sub = become_subreaper()
    store.set_meta("runner_identity", runner.identity)
    store.set_meta("runner_pid", os.getpid())
    store.set_meta("runner_started_at", now())
    print(f"runner: listening on {config.RUNNER_SOCKET} pid={os.getpid()} "
          f"subreaper={sub}", flush=True)

    def heartbeat():
        while runner.running:
            try:
                store.set_meta("runner_heartbeat", now())
            except Exception as exc:
                sys.stderr.write(f"runner heartbeat failed: {exc}\n")
            time.sleep(config.HEARTBEAT_INTERVAL_SECONDS)

    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        runner.serve(sock)
    finally:
        sock.close()
        try:
            os.unlink(config.RUNNER_SOCKET)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
