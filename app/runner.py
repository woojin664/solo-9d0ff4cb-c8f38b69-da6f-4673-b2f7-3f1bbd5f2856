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

``START`` spawns the sample and returns its pid.  ``READY`` waits for the
startup outcome.  A sample can exit before ``READY`` arrives -- it prints
``PREVIEW_ERROR`` and exits when it cannot bind, or it is killed outright --
so the runner keeps the child's exit status and its unread output after the
process is gone.  ``READY`` then reports what the child actually printed, or,
when it printed nothing, its real exit code or terminating signal.  The result
stays available for at least ``START_RESULT_TTL_SECONDS`` (longer than any
caller can still be waiting) and is dropped after it is collected.

Every child gets its own watcher thread.  It drains stdout, observes the exit
with ``Popen.poll()`` (never a bare ``waitpid(-1)``, which could consume a
status another thread is about to collect) and therefore reaps the process even
when the web process has already given up and gone away.

    {"cmd": "PING",  "args": {}}
    {"cmd": "KILL",  "args": {"pid": 1234}}     # demo tool, opt-in
"""
import json
import os
import select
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

READ_CHUNK = 64 * 1024
WATCH_TICK_SECONDS = 0.2
# After the process is gone, keep reading briefly so output written just
# before the exit is not lost.  An inherited pipe kept open by a grandchild
# must not hold the watcher forever.
FINAL_DRAIN_SECONDS = 0.5
# READY for a child this runner process did not start (e.g. it was started
# before a runner restart): look for a concurrent record for a moment, then
# answer from the process itself.
ORPHAN_WAIT_SECONDS = 1.0


def become_subreaper() -> bool:
    if _libc is None:
        return False
    try:
        return _libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except Exception:
        return False


def exit_reason(rc) -> str:
    """Describe a ``Popen.returncode`` as an exit code or a terminating signal.

    ``Popen.returncode`` is already decoded: ``>= 0`` is an exit code, a
    negative value means the process was killed by ``-rc``.
    """
    if rc is None:
        return "process exited before reporting readiness"
    if rc < 0:
        sig = -rc
        try:
            name = signal.Signals(sig).name
        except ValueError:
            name = f"signal {sig}"
        return f"process was killed by {name} (signal {sig})"
    return f"process exited with code {rc}"


class Child:
    """One started preview and the result of its early startup phase.

    Only the watcher thread touches the stdout pipe; ``collect`` only reads
    the parsed result under the lock.  After the result has been collected the
    output is discarded (but still drained, so the sample never blocks writing
    to a full pipe) and the watcher closes the pipe once the process exits.
    """

    def __init__(self, popen: subprocess.Popen):
        self.popen = popen
        self.pid = popen.pid
        self.created = time.monotonic()
        self.cond = threading.Condition()
        self.buf = b""             # stdout not yet parsed into lines
        self.accept_output = True  # False once the start result is collected
        self.ready = None          # pid read from PREVIEW_READY
        self.error = None          # message read from PREVIEW_ERROR
        self.status = None         # Popen.returncode, once the process exited
        self.done = False          # process exited and output fully drained
        self.stdout = popen.stdout

    # -- watcher side --------------------------------------------------------
    def feed(self, chunk: bytes) -> None:
        with self.cond:
            if self.accept_output:
                self.buf += chunk
                self._parse_lines()
            self.cond.notify_all()

    def _parse_lines(self) -> None:
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            self._parse_line(line.decode("utf-8", "replace"))

    def _parse_line(self, text: str) -> None:
        text = text.strip()
        if text.startswith("PREVIEW_READY"):
            parts = text.split()
            try:
                ready_pid = int(parts[2]) if len(parts) > 2 else self.pid
            except ValueError:
                ready_pid = self.pid
            if self.ready is None and self.error is None:
                self.ready = ready_pid
        elif text.startswith("PREVIEW_ERROR"):
            message = text[len("PREVIEW_ERROR"):].strip()
            # The sample prints "<token> <reason>"; keep the reason.
            tokens = message.split(None, 1)
            if len(tokens) == 2:
                message = tokens[1]
            if self.ready is None:
                self.error = message or "sample reported a startup error"

    def set_status(self, status) -> None:
        with self.cond:
            if self.status is None:
                self.status = status
            self.cond.notify_all()

    def finish(self) -> None:
        """Process gone and stdout at EOF (or the drain grace expired)."""
        with self.cond:
            if self.status is None and self.popen.returncode is not None:
                self.status = self.popen.returncode
            if self.buf and self.accept_output:
                # A last line may lack its newline.
                self._parse_line(self.buf.decode("utf-8", "replace"))
            self.buf = b""
            self.done = True
            self.cond.notify_all()

    def close_stdout(self) -> None:
        try:
            self.stdout.close()
        except (OSError, ValueError):
            pass

    # -- READY side ----------------------------------------------------------
    def collect(self, timeout: float) -> dict:
        """Wait for readiness or an early failure, up to *timeout* seconds."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                if self.ready is not None:
                    info = procs.read_pid_info(self.ready)
                    self.accept_output = False
                    return {"ok": True, "pid": self.ready,
                            "pid_start": info.starttime if info else None,
                            "start_status": "ready"}
                if self.done:
                    self.accept_output = False
                    if self.error is not None:
                        return {"ok": False, "error": self.error,
                                "start_status": "error",
                                "exit": exit_reason(self.status)}
                    return {"ok": False, "error": exit_reason(self.status),
                            "start_status": "exited",
                            "exit": exit_reason(self.status)}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.accept_output = False
                    return {"ok": False,
                            "error": "timeout waiting for the sample to become ready",
                            "start_status": "timeout"}
                self.cond.wait(min(remaining, WATCH_TICK_SECONDS))


class Runner:
    def __init__(self, store: Store):
        self.store = store
        # pid -> Child, only until its early result is collected or expires.
        self.pending = {}
        self.lock = threading.Lock()
        self.running = True
        self.identity = f"runner-{socket.gethostname()}-{os.getpid()}"
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)
        # No SIGCHLD handler on purpose.  The watcher threads observe every
        # child with Popen.poll(), so exits are reaped promptly and no signal
        # handler can run while a lock is held.

    def _on_stop(self, *_):
        # Previews are deliberately left running: they have their own session
        # and their own hard deadline, and the manager keeps tracking them.
        self.running = False

    # -- child watching ------------------------------------------------------
    def _watch(self, child: Child):
        """Drain stdout and observe the exit for the lifetime of the child.

        Runs in its own daemon thread per child, so a slow sample never blocks
        the accept loop or another preview's startup.
        """
        fd = child.stdout.fileno() if child.stdout else None
        if fd is not None:
            try:
                os.set_blocking(fd, False)
            except OSError:
                fd = None

        def pump(timeout: float) -> bool:
            """Read available output; return True at EOF."""
            try:
                ready, _, _ = select.select([fd], [], [], timeout)
            except (OSError, ValueError):
                return True
            if not ready:
                return False
            try:
                chunk = os.read(fd, READ_CHUNK)
            except BlockingIOError:
                return False
            except OSError:
                return True
            if not chunk:
                return True
            child.feed(chunk)
            return False

        if fd is None:
            status = self._wait_exit(child)
        else:
            while True:
                status = child.popen.poll()
                if status is not None:
                    break
                # Drain available output and never let a grandchild that
                # inherited the pipe block the sample or us.  EOF is not a
                # reason to stop: the process itself is what we wait for.
                if pump(WATCH_TICK_SECONDS):
                    time.sleep(WATCH_TICK_SECONDS)  # pipe closed; avoid spin
            child.set_status(status)
            # Collect output written just before the exit.  A grandchild that
            # inherited the pipe must not hold us here.
            deadline = time.monotonic() + FINAL_DRAIN_SECONDS
            while time.monotonic() < deadline:
                if pump(min(WATCH_TICK_SECONDS, deadline - time.monotonic())):
                    break
        child.finish()
        child.close_stdout()
        # A result nobody collected is kept for READY until it expires; the
        # process itself is already reaped at this point.
        self._expire()

    @staticmethod
    def _wait_exit(child: Child) -> int:
        while True:
            try:
                status = child.popen.poll()
            except OSError:
                return -1
            if status is not None:
                return status
            time.sleep(WATCH_TICK_SECONDS)

    def _pending_add(self, child: Child):
        with self.lock:
            self.pending[child.pid] = child
            excess = len(self.pending) - config.MAX_START_RESULTS
            if excess > 0:
                oldest = sorted(self.pending.values(),
                                key=lambda c: c.created)[:excess]
                for old in oldest:
                    self.pending.pop(old.pid, None)

    def _forget(self, child: Child):
        """Drop a recorded result (caller already has it or will never ask).

        The watcher thread keeps draining and closes the pipe itself; this
        only stops the result from being offered to a later READY.
        """
        with self.lock:
            self.pending.pop(child.pid, None)

    def _expire(self):
        """Expire results nobody collected, e.g. because the web process died."""
        now_mono = time.monotonic()
        with self.lock:
            stale = [c for c in self.pending.values()
                     if now_mono - c.created > config.START_RESULT_TTL_SECONDS]
            for child in stale:
                self.pending.pop(child.pid, None)

    def sweep(self):
        self._expire()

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
        # Demo-only startup failures, enabled together with the demo tools.
        if config.ENABLE_DEMO_TOOLS:
            fail_mode = str(args.get("fail_mode") or "").strip()
            if fail_mode in config.DEMO_START_MODES:
                argv += ["--fail-mode", fail_mode]
                if fail_mode == "slow":
                    # Outlive the readiness wait so the page really sees a
                    # startup timeout, whatever the configured timeout is.
                    slow = max(config.DEMO_SLOW_SECONDS,
                               config.RUNNER_START_TIMEOUT_SECONDS + 5)
                    argv += ["--slow-seconds", str(slow)]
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
        child = Child(popen)
        self._pending_add(child)
        threading.Thread(target=self._watch, args=(child,),
                         name=f"watch-{popen.pid}", daemon=True).start()
        return {"ok": True, "pid": popen.pid,
                "pid_start": info.starttime if info else None,
                "identity": self.identity}

    def wait_ready(self, pid: int, timeout: float) -> dict:
        with self.lock:
            child = self.pending.get(pid)
        if child is None:
            return self._wait_unknown(pid, timeout)
        try:
            reply = child.collect(timeout)
        finally:
            # The caller now owns the result; do not keep it (the watcher
            # thread still reaps the process when it exits).
            self._forget(child)
        return reply

    def _wait_unknown(self, pid: int, timeout: float) -> dict:
        """READY for a pid without a recorded start result.

        Either the result was already collected/expired (the caller is asking
        twice, or after the runner restarted) or the process predates this
        runner.  Answer with the best evidence available instead of a bare
        "unknown child".
        """
        deadline = time.monotonic() + min(timeout, ORPHAN_WAIT_SECONDS)
        while time.monotonic() < deadline:
            with self.lock:
                child = self.pending.get(pid)
            if child is not None:
                return self.wait_ready(
                    pid, max(0.05, deadline - time.monotonic()))
            time.sleep(0.05)
        info = procs.read_pid_info(pid)
        if info is not None and info.alive:
            return {"ok": False,
                    "error": "the startup result is no longer available "
                             "(already collected, expired, or started by a "
                             "previous runner); the process is still running",
                    "start_status": "unavailable"}
        return {"ok": False,
                "error": "the startup result is no longer available "
                         "(already collected, expired, or started by a "
                         "previous runner); the process is gone",
                "start_status": "unavailable"}

    # -- server --------------------------------------------------------------
    def serve(self, sock: socket.socket):
        sock.settimeout(1.0)
        while self.running:
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                self.sweep()
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
            self.sweep()
        self.sweep()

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
            with self.lock:
                pending = list(self.pending.values())
            return {"ok": True, "pid": os.getpid(), "identity": self.identity,
                    "identity": self.identity,
                    "children": len(pending),
                    "pending_results": len(pending),
                    "running": sum(1 for c in pending if c.status is None)}
        if cmd == "START":
            return self.start(args)
        if cmd == "READY":
            return self.wait_ready(int(args["pid"]),
                                   config.RUNNER_START_TIMEOUT_SECONDS)
        if cmd == "FORGET":
            # The caller stopped waiting; drop the result now.  The watcher
            # thread still drains the pipe and reaps the process when it exits.
            pid = int(args["pid"])
            with self.lock:
                child = self.pending.pop(pid, None)
            if child is not None:
                with child.cond:
                    child.accept_output = False
            return {"ok": True, "forgotten": child is not None}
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
