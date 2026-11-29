"""Shared helpers for the local self-tests.

Runs the real supervisor.py (the container entrypoint) in an isolated data
directory with a low port range, and exposes the same HTTP/control APIs the
page uses.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")


def free_port_range(count, start=None):
    """Pick a run of ports that is currently free on the loopback."""
    start = start or 24000
    chosen = []
    port = start
    while len(chosen) < count and port < 65000:
        if _free(port):
            chosen.append(port)
        else:
            chosen = []
        port += 1
    if len(chosen) != count:
        raise RuntimeError("could not find a free port block")
    return chosen[0], chosen[-1]


def _free(port):
    for family, host in ((socket.AF_INET, "0.0.0.0"),):
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            s.bind((host, port))
        except OSError:
            s.close()
            return False
        s.close()
    return True


def http(method, url, body=None, timeout=15):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype:
                return resp.status, json.loads(raw or b"{}")
            return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw.decode("utf-8", "replace")


class Platform:
    def __init__(self, port_min=None, port_max=None, web_port=None, demo=True):
        self.dir = tempfile.mkdtemp(prefix="preview-selftest-")
        self.data = os.path.join(self.dir, "data")
        os.makedirs(self.data)
        if port_min is None:
            port_min, port_max = free_port_range(12)
        self.port_min = port_min
        self.port_max = port_max
        self.web_port = web_port or _pick_web_port()
        self.foreign_port = _pick_web_port()
        self.proc = None
        self.demo = demo
        self.env_extra = {}

    @property
    def base(self):
        return f"http://127.0.0.1:{self.web_port}"

    def start(self):
        env = dict(os.environ)
        env.update({
            "PREVIEW_DATA_DIR": self.data,
            "PREVIEW_PORT_MIN": str(self.port_min),
            "PREVIEW_PORT_MAX": str(self.port_max),
            "PREVIEW_WEB_PORT": str(self.web_port),
            "PREVIEW_PUBLIC_HOST": "127.0.0.1",
            "PREVIEW_ENABLE_DEMO_TOOLS": "1" if self.demo else "0",
            "PREVIEW_FOREIGN_PORT": str(self.foreign_port),
            "PREVIEW_FOREIGN_CONTROL_URL": f"http://127.0.0.1:{self.foreign_port}",
            "PREVIEW_RECONCILE_INTERVAL": "1",
            "PREVIEW_HEARTBEAT_INTERVAL": "1",
            "PREVIEW_HEARTBEAT_STALE": "6",
            "PREVIEW_STOP_GRACE": "2",
            "PREVIEW_PORT_CONFIRM_DELAY": "1",
            "PREVIEW_REAP_LEASE": "4",
            "PREVIEW_RUNNER_START_TIMEOUT": "4",
            "PREVIEW_START_RESULT_TTL": "8",
            "PREVIEW_DEMO_SLOW": "20",
            "PYTHONUNBUFFERED": "1",
        })
        env.update(self.env_extra)
        log_path = os.path.join(self.dir, "supervisor.log")
        self.log = open(log_path, "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-I", os.path.join(APP, "supervisor.py")],
            env=env, cwd=APP, stdout=self.log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                status, _ = http("GET", self.base + "/healthz", timeout=2)
                if status == 200:
                    return self
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.2)
        raise RuntimeError("platform did not come up:\n" + self.tail())

    def tail(self, n=120):
        try:
            with open(os.path.join(self.dir, "supervisor.log")) as fh:
                return "".join(fh.readlines()[-n:])
        except OSError:
            return ""

    def state(self):
        return http("GET", self.base + "/api/state")[1]

    def events(self):
        return http("GET", self.base + "/api/events")[1]

    def preview(self, preview_id):
        for p in self.state()["previews"]:
            if p["id"] == preview_id:
                return p
        return None

    def create(self, ttl=60, label="test", fail_mode=None):
        body = {"ttl": ttl, "label": label}
        if fail_mode:
            body["fail_mode"] = fail_mode
        status, body = http("POST", self.base + "/api/previews",
                            body, timeout=60)
        if status != 201:
            raise AssertionError(f"create failed {status}: {body}")
        return body["preview"]

    def stop(self, preview_id):
        return http("POST", f"{self.base}/api/previews/{preview_id}/stop", {})

    def restart_manager(self):
        return http("POST", self.base + "/api/demo/restart-manager", {}, timeout=40)

    def wait_until(self, predicate, timeout=25, interval=0.25, what="condition"):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(interval)
        raise AssertionError(f"timeout waiting for {what}; last={last}\n{self.tail(60)}")

    def preview_until(self, preview_id, predicate, timeout=25, what="preview state"):
        return self.wait_until(
            lambda: (lambda p: p if p and predicate(p) else None)(self.preview(preview_id)),
            timeout=timeout, what=what)

    def shutdown(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        try:
            self.log.close()
        except Exception:
            pass
        # Kill any previews left behind by this run.
        _kill_mock_previews(self.data)
        time.sleep(0.3)
        _kill_mock_previews(self.data)
        shutil.rmtree(self.dir, ignore_errors=True)


def _pick_web_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _kill_mock_previews(data_dir):
    """Kill previews started by this platform (their argv has no data dir, so
    match on PREVIEW_DATA_DIR in the environment)."""
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "mock_preview.py" not in cmd:
            continue
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                env = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if f"PREVIEW_DATA_DIR={data_dir}" in env:
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def port_owner(port):
    """Return pid listening on *port* using the same logic as the app."""
    sys.path.insert(0, APP)
    import procs
    listening, pid = procs.port_listener(port)
    return pid if listening else None


def is_free(port):
    sys.path.insert(0, APP)
    import procs
    return procs.port_free(port)


def wait_free(port, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_free(port):
            return True
        time.sleep(0.2)
    return False


def pid_exists(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
