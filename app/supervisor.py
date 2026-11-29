#!/usr/bin/env python3
"""Container entrypoint: a tiny process supervisor.

Runs as PID 1 in the platform container and launches four independent
processes:

    runner   -- spawns preview HTTP servers (never restarted in the demo)
    manager  -- expiry + reclamation (restartable on its own)
    web      -- demo page + JSON API
    foreign  -- demo helper that can bind a port out from under a preview

They deliberately are separate OS processes: restarting ``manager`` only kills
that one process, exactly like restarting the management daemon on a shared CI
host.  Previews are children of ``runner`` in their own sessions, so they keep
running with the same port and the same ``expires_at``.

The supervisor also answers control requests on a Unix socket:

    {"cmd": "restart-manager"}  -> {"ok": true, "old_pid": ..., "new_pid": ...}
    {"cmd": "status"}           -> {"ok": true, "children": {...}}

``ctl.py`` and the web page use it.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
from store import Store, now  # noqa: E402

CONTROL_SOCKET = config.CONTROL_SOCKET

PROCS = [
    # name, script, extra env
    ("foreign", "foreign_service.py",
     {"FOREIGN_PORT": str(config.FOREIGN_PORT)}),
    ("runner", "runner.py", {}),
    ("manager", "manager.py", {}),
    ("web", "web.py", {}),
]

try:
    import ctypes

    _libc = ctypes.CDLL(None, use_errno=True) if sys.platform.startswith("linux") else None
except Exception:  # pragma: no cover
    _libc = None

PR_SET_CHILD_SUBREAPER = 36


class Child:
    def __init__(self, name, script, env):
        self.name = name
        self.script = script
        self.env = env
        self.proc = None
        self.stopping = False
        self.restart_count = 0
    def start(self):
        env = dict(os.environ)
        env.update(self.env)
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("PYTHONPATH", config.APP_DIR)
        argv = [sys.executable, "-I", os.path.join(config.APP_DIR, self.script)]
        self.proc = subprocess.Popen(
            argv, env=env, cwd=config.APP_DIR,
            stdin=subprocess.DEVNULL,
            # inherit stdout/stderr so `docker compose logs` shows everything
        )
        return self.proc.pid

    def stop(self, timeout=8.0):
        if self.proc is None or self.proc.poll() is not None:
            return
        self.stopping = True
        try:
            self.proc.send_signal(signal.SIGTERM)
        except OSError:
            return
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            try:
                self.proc.kill()
                self.proc.wait(3)
            except (OSError, subprocess.TimeoutExpired):
                pass


class Supervisor:
    def __init__(self):
        self.children = {
            name: Child(name, script, extra) for name, script, extra in PROCS
        }
        self.order = [name for name, _, _ in PROCS]
        self.lock = threading.RLock()
        self.running = True
        self.store = None

    def log(self, message):
        print(f"supervisor: {message}", flush=True)

    def event(self, kind, message, preview_id=None):
        try:
            if self.store is None:
                self.store = Store(config.DB_PATH)
            with self.store.write() as c:
                c.execute(
                    "INSERT INTO events(ts, kind, preview_id, message) "
                    "VALUES(?,?,?,?)", (now(), kind, preview_id, message),
                )
        except Exception:
            pass

    def start_child(self, name):
        child = self.children[name]
        with self.lock:
            pid = child.start()
        self.log(f"started {name} pid={pid}")
        return pid

    def restart_manager(self):
        child = self.children["manager"]
        with self.lock:
            old_pid = child.proc.pid if child.proc else None
            self.log(f"restarting manager (pid {old_pid})")
            child.stop(timeout=8.0)
            # A brief pause so the old manager's heartbeat is clearly stale to
            # the web page -- the restart is observable, as on a real host.
            time.sleep(1.5)
            child.stopping = False
            pid = child.start()
            child.restart_count += 1
        self.event("manager-restart",
                   f"管理进程已按要求重启（pid {old_pid} → {pid}），"
                   f"预览不受影响，继续回收到期与未完成的实例")
        return {"ok": True, "old_pid": old_pid, "new_pid": pid}

    def monitor(self):
        """Restart a crashed process; manager crashes are auto-recovered."""
        while self.running:
            time.sleep(0.5)
            for name in self.order:
                child = self.children[name]
                if child.stopping or child.proc is None:
                    continue
                rc = child.proc.poll()
                if rc is None:
                    continue
                if self.running:
                    self.log(f"{name} exited with {rc}; restarting")
                    if name == "manager":
                        self.event(
                            "manager-restart",
                            f"管理进程意外退出（code {rc}），已自动重启并继续回收")
                    child.proc = None
                    try:
                        self.start_child(name)
                    except Exception:
                        self.log("restart failed:\n" + traceback.format_exc())

    def serve_control(self):
        try:
            os.unlink(CONTROL_SOCKET)
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(CONTROL_SOCKET)
        os.chmod(CONTROL_SOCKET, 0o666)
        sock.listen(16)
        sock.settimeout(1.0)
        while self.running:
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._control_conn, args=(conn,),
                             daemon=True).start()
        sock.close()

    def _control_conn(self, conn):
        with conn:
            try:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                request = json.loads(data.decode("utf-8") or "{}")
                cmd = request.get("cmd")
                if cmd == "restart-manager":
                    reply = self.restart_manager()
                elif cmd == "status":
                    reply = {
                        "ok": True,
                        "children": {
                            name: {
                                "pid": child.proc.pid if child.proc else None,
                                "alive": bool(child.proc and child.proc.poll() is None),
                                "restarts": child.restart_count,
                            }
                            for name, child in self.children.items()
                        },
                    }
                else:
                    reply = {"ok": False, "error": f"unknown command {cmd!r}"}
            except Exception as exc:
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass

    def shutdown(self, *_):
        if not self.running:
            return
        self.running = False
        self.log("shutting down")
        for name in reversed(self.order):
            self.children[name].stop()
        try:
            os.unlink(CONTROL_SOCKET)
        except OSError:
            pass
        os._exit(0)

    def run(self):
        if _libc is not None:
            try:
                _libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
            except Exception:
                pass
        signal.signal(signal.SIGTERM, self.shutdown)
        signal.signal(signal.SIGINT, self.shutdown)
        # Only SIGTERM/SIGINT stop the container; SIGHUP from a terminal going
        # away must not take previews down.
        signal.signal(signal.SIGHUP, lambda *_: None)

        os.makedirs(config.DATA_DIR, exist_ok=True)
        try:
            self.store = Store(config.DB_PATH)
        except Exception:
            self.log("cannot open the database yet:\n" + traceback.format_exc())

        # Order matters: runner before web/manager (web needs the runner
        # socket), and the manager before the page is used.
        for name in ("foreign", "runner", "manager", "web"):
            try:
                self.start_child(name)
            except Exception:
                self.log(f"failed to start {name}:\n" + traceback.format_exc())
        self.event("supervisor-started", "平台进程启动（runner / manager / web / foreign）")

        threading.Thread(target=self.serve_control, daemon=True).start()
        threading.Thread(target=self.monitor, daemon=True).start()
        while self.running:
            time.sleep(0.5)


def main() -> int:
    Supervisor().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
