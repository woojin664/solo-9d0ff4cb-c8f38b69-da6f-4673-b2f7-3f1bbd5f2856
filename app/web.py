#!/usr/bin/env python3
"""Preview control plane: allocation, start, stop requests, demo page.

This process never signals a preview and never releases a port.  It reserves a
port (a durable claim in SQLite), asks the runner to spawn the sample server,
and records evidence.  All reclamation -- expiry, manual stop, crash cleanup --
belongs to the manager.
"""
import datetime as dt
import json
import os
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import procs  # noqa: E402
from page import PAGE  # noqa: E402
from store import Store, now  # noqa: E402


# ---------------------------------------------------------------------------
# Runner client
# ---------------------------------------------------------------------------

class RunnerError(RuntimeError):
    pass


def runner_call(cmd: str, *args, timeout: float = 20.0):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(config.RUNNER_SOCKET)
        payload = json.dumps({"cmd": cmd, "args": _as_args(cmd, args)}) + "\n"
        sock.sendall(payload.encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise RunnerError(f"预览运行器不可用（{exc}）") from exc
    except socket.timeout as exc:
        raise RunnerError("预览运行器响应超时") from exc
    finally:
        sock.close()
    return _parse_reply(buf, "运行器")


_ARG_NAMES = {
    "PING": (),
    "READY": ("pid",),
    "FORGET": ("pid",),
    "KILL": ("pid",),
}
_START_FIELDS = ("port", "token", "expires_at", "ttl", "label", "instance_id",
                 "fail_mode")
_URL_RE = re.compile(r"https?://")


def _parse_reply(buf: bytes, who: str):
    try:
        reply = json.loads(buf.decode("utf-8").strip() or "{}")
    except json.JSONDecodeError as exc:
        raise RunnerError(f"{who}返回无法解析：{buf!r}") from exc
    if not isinstance(reply, dict):
        raise RunnerError(f"{who}返回格式不对：{buf!r}")
    return reply


def _as_args(cmd: str, args) -> dict:
    if cmd == "START":
        return dict(zip(_START_FIELDS, args))
    return dict(zip(_ARG_NAMES.get(cmd, ()), args))


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------

class AllocationError(RuntimeError):
    pass


def reserve_port(store: Store):
    """Reserve a port atomically.  Returns (port, preview_id); claim is written.

    A port is only handed out when:
      * it is not claimed in the database (durable across restarts);
      * nothing is listening on it and a bind to it succeeds.
    The claim insert re-checks the database inside ``BEGIN IMMEDIATE``, so two
    concurrent browser tabs cannot pick the same port.  The bind check is done
    outside the write lock (it is the slow part) and a lost race simply makes
    the preview fail to start, which the manager then cleans up.
    """
    for _attempt in range(config.ALLOCATE_ATTEMPTS):
        with store.read() as c:
            claimed = {r["port"] for r in c.execute("SELECT port FROM port_claims")}
        candidates = [p for p in range(config.PORT_MIN, config.PORT_MAX + 1)
                      if p not in claimed]
        random.shuffle(candidates)
        listeners = procs.listening_ports()
        for port in candidates[:200]:
            if port in listeners or not procs.bindable(port):
                continue
            with store.write() as c:
                if c.execute("SELECT 1 FROM port_claims WHERE port = ?",
                             (port,)).fetchone():
                    continue
                cur = c.execute(
                    "INSERT INTO previews(port, label, ttl_seconds, created_at, "
                    "expires_at, state, reason, updated_at) "
                    "VALUES(?, '', ?, ?, ?, 'starting', '', ?)",
                    (port, config.DEFAULT_TTL_SECONDS, now(),
                     now() + config.DEFAULT_TTL_SECONDS, now()),
                )
                preview_id = cur.lastrowid
                c.execute(
                    "INSERT INTO port_claims(port, preview_id, claimed_at) "
                    "VALUES(?, ?, ?)",
                    (port, preview_id, now()),
                )
                return port, preview_id
        time.sleep(0.05)
    raise AllocationError("端口范围内没有空闲端口可用")


# ---------------------------------------------------------------------------
# Preview operations used by the HTTP layer
# ---------------------------------------------------------------------------

def create_preview(store: Store, label: str, ttl: int, fail_mode: str = ""):
    label = (label or "").strip()[:80]
    ttl = max(config.MIN_TTL_SECONDS, min(ttl or config.DEFAULT_TTL_SECONDS,
                                          config.MAX_TTL_SECONDS))
    if not config.ENABLE_DEMO_TOOLS or fail_mode not in config.DEMO_START_MODES:
        fail_mode = ""
    port, preview_id = reserve_port(store)
    token = os.urandom(6).hex()
    anchor = now()
    expires_at = anchor + ttl

    with store.write() as c:
        c.execute(
            "UPDATE previews SET token = ?, label = ?, started_at = ?, ttl_seconds = ?, "
            "expires_at = ?, updated_at = ? WHERE id = ?",
            (token, label, anchor, ttl, expires_at, now(), preview_id),
        )

    try:
        reply = runner_call(
            "START", port, token, f"{expires_at:.3f}", str(ttl), label or "-",
            preview_id, fail_mode,
        )
    except RunnerError as exc:
        _abort_start(store, preview_id, str(exc))
        raise

    if not reply.get("ok"):
        _abort_start(store, preview_id, reply.get("error", "spawn failed"))
        return store.preview(preview_id)

    spawn_pid = reply.get("pid")
    # Record the pid immediately so a manager restart during startup can find
    # (and clean up) the instance even if the web process is interrupted.
    with store.write() as c:
        c.execute(
            "UPDATE previews SET pid = COALESCE(pid, ?), "
            "pid_start = COALESCE(pid_start, ?), updated_at = ? "
            "WHERE id = ? AND state = 'starting'",
            (spawn_pid, reply.get("pid_start"), now(), preview_id),
        )
    try:
        ready = runner_call("READY", spawn_pid, timeout=config.RUNNER_START_TIMEOUT_SECONDS + 10)
    except RunnerError as exc:
        ready = {"ok": False, "error": str(exc)}
        # Stop waiting: tell the runner to drop a result nobody will collect.
        try:
            runner_call("FORGET", spawn_pid, timeout=2)
        except RunnerError:
            pass

    with store.write() as c:
        fresh = c.execute("SELECT * FROM previews WHERE id = ?", (preview_id,)).fetchone()
        if ready.get("ok"):
            if fresh["state"] == "starting":
                c.execute(
                    "UPDATE previews SET pid = ?, pid_start = ?, state = 'running', "
                    "detail = '', updated_at = ? WHERE id = ? AND state = 'starting'",
                    (ready.get("pid") or spawn_pid, ready.get("pid_start"),
                     now(), preview_id),
                )
                _event(c, "created", preview_id,
                       f"预览 #{preview_id} 已启动：端口 {port}，"
                       f"到期 {fmt_ts(expires_at, with_date=True)}")
            # else: the manager already started reclaiming (e.g. short TTL).
        else:
            error = ready.get("error") or "did not become ready"
            detail = f"start failed: {error}"
            exit_info = ready.get("exit")
            if exit_info and exit_info != error:
                detail += f" ({exit_info})"
            # Keep the error on the row even if the manager has already moved
            # the preview on; the page shows it after the detail is replaced.
            c.execute(
                "UPDATE previews SET start_error = CASE WHEN start_error = '' "
                "THEN ? ELSE start_error END, updated_at = ? WHERE id = ?",
                (detail, now(), preview_id),
            )
            if fresh["state"] == "starting":
                c.execute(
                    "UPDATE previews SET state = 'stopping', reason = 'start-failed', "
                    "detail = ?, stopping_at = ?, pid = COALESCE(pid, ?), "
                    "updated_at = ? WHERE id = ?",
                    (detail, now(), spawn_pid, now(), preview_id),
                )
            _event(c, "start-failed", preview_id,
                   f"预览 #{preview_id} 启动失败（端口 {port}）：{error}"
                   + (f"；{exit_info}" if exit_info and exit_info != error else "")
                   + "，交由管理进程回收")
    return store.preview(preview_id)


def _abort_start(store: Store, preview_id: int, error: str):
    detail = f"start failed: {error}"
    with store.write() as c:
        c.execute(
            "UPDATE previews SET state = 'stopping', reason = 'start-failed', "
            "detail = ?, start_error = CASE WHEN start_error = '' THEN ? "
            "ELSE start_error END, stopping_at = ?, updated_at = ? "
            "WHERE id = ? AND state = 'starting'",
            (detail, detail, now(), now(), preview_id),
        )
        _event(c, "start-failed", preview_id,
               f"预览 #{preview_id} 启动失败：{error}")


def request_stop(store: Store, preview_id: int):
    """Mark a preview for reclamation; the manager performs the shutdown."""
    with store.write() as c:
        row = c.execute("SELECT * FROM previews WHERE id = ?", (preview_id,)).fetchone()
        if row is None:
            return None, "预览不存在"
        if row["state"] == "exited":
            return row, None
        if row["state"] in ("stopping", "terminating"):
            return row, None
        c.execute(
            "UPDATE previews SET state = 'stopping', reason = 'manual', detail = ?, "
            "stopping_at = ?, sigterm_at = NULL, sigkill_at = NULL, verify_at = NULL, "
            "updated_at = ? WHERE id = ? AND state IN ('starting','running')",
            ("manual stop requested", now(), now(), preview_id),
        )
        _event(c, "stop-requested", preview_id,
               f"收到手动回收请求：预览 #{preview_id}（端口 {row['port']}）")
    return store.preview(preview_id), None


def _event(conn, kind, preview_id, message):
    conn.execute(
        "INSERT INTO events(ts, kind, preview_id, message) VALUES(?,?,?,?)",
        (now(), kind, preview_id, message),
    )


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------

def fmt_ts(ts, with_date=False):
    if ts is None:
        return "—"
    fmt = "%Y-%m-%d %H:%M:%S" if with_date else "%H:%M:%S"
    return dt.datetime.fromtimestamp(ts).strftime(fmt)


def fmt_duration(seconds):
    if seconds is None:
        return "—"
    seconds = int(seconds)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    if seconds >= 3600:
        return f"{sign}{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{sign}{seconds // 60}m{seconds % 60:02d}s"
    return f"{sign}{seconds}s"


def preview_view(store: Store, row, listeners=None):
    port = row["port"]
    if listeners is None:
        listening, owner = procs.port_listener(port)
    else:
        listening = port in listeners
        owner = listeners.get(port)
    claimed = store.conn.execute(
        "SELECT 1 FROM port_claims WHERE port = ?", (port,)
    ).fetchone() is not None
    alive = bool(row["pid"] and procs.pid_matches(row["pid"], row["pid_start"]))
    remaining = (row["expires_at"] or 0) - now()
    url = f"http://{config.PUBLIC_HOST}:{port}/"
    if row["state"] == "exited":
        url = None
    return {
        "id": row["id"],
        "port": port,
        "pid": row["pid"],
        "label": row["label"],
        "state": row["state"],
        "reason": row["reason"],
        "detail": row["detail"],
        "start_error": row["start_error"] or "",
        "url": url,
        "alive": alive,
        "listening": listening,
        "listener_pid": owner,
        "claimed": claimed,
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "remaining": remaining,
        "remaining_text": fmt_duration(remaining),
        "expires_text": fmt_ts(row["expires_at"], with_date=True),
        "created_text": fmt_ts(row["created_at"]),
        "ttl": row["ttl_seconds"],
        "reclaimed_at": row["reclaimed_at"],
    }


def manager_status(store: Store):
    beat = store.get_meta("manager_heartbeat")
    try:
        beat = float(beat)
    except (TypeError, ValueError):
        beat = 0.0
    age = now() - beat if beat else None
    alive = age is not None and age <= config.HEARTBEAT_STALE_SECONDS
    return {
        "alive": alive,
        "heartbeat_age": age,
        "identity": store.get_meta("manager_identity") or "",
        "started_at": store.get_meta("manager_started_at"),
        "stale_after": config.HEARTBEAT_STALE_SECONDS,
    }


def web_identity(store: Store):
    ident = store.get_meta("web_identity")
    if not ident:
        ident = f"web-{socket.gethostname()}-{os.getpid()}"
        store.set_meta("web_identity", ident)
    return ident


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "PreviewPlatform/1.0"
    store: Store = None  # injected in main()

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] " + (fmt % args) + "\n")

    # -- plumbing -----------------------------------------------------------
    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, body: str, status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(min(length, 64 * 1024))
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _preview_id(self):
        try:
            return int(self.path.split("/")[3])
        except (IndexError, ValueError):
            return None

    # -- routes -------------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._html(PAGE)
            return
        if path == "/api/state":
            self._json(self.state_payload())
            return
        if path == "/healthz":
            self._json({"ok": True, "manager": manager_status(self.store)})
            return
        if path == "/api/events":
            rows = self.store.conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT 60"
            ).fetchall()
            self._json([
                {"ts": r["ts"], "kind": r["kind"], "preview_id": r["preview_id"],
                 "message": r["message"], "time": fmt_ts(r["ts"])}
                for r in rows
            ])
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/previews":
            body = self._body()
            try:
                ttl = int(body.get("ttl") or config.DEFAULT_TTL_SECONDS)
            except (TypeError, ValueError):
                ttl = config.DEFAULT_TTL_SECONDS
            label = body.get("label") or ""
            fail_mode = str(body.get("fail_mode") or "")
            try:
                row = create_preview(self.store, label, ttl, fail_mode)
            except AllocationError as exc:
                self._json({"error": str(exc)}, 409)
                return
            except RunnerError as exc:
                self._json({"error": str(exc)}, 503)
                return
            self._json({"preview": preview_view(self.store, row)}, 201)
            return

        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "previews" \
                and parts[3] == "stop":
            preview_id = self._preview_id()
            row, error = request_stop(self.store, preview_id)
            if error:
                self._json({"error": error}, 404)
                return
            self._json({"preview": preview_view(self.store, row)})
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "previews" \
                and parts[3] == "crash" and config.ENABLE_DEMO_TOOLS:
            preview_id = self._preview_id()
            row = self.store.preview(preview_id)
            if row is None:
                self._json({"error": "预览不存在"}, 404)
                return
            if not row["pid"]:
                self._json({"error": "该预览没有 pid"}, 409)
                return
            reply = runner_call("KILL", row["pid"])
            self._json({"runner": reply})
            return

        if path == "/api/demo/restart-manager" and config.ENABLE_DEMO_TOOLS:
            try:
                reply = control_call("restart-manager")
            except RunnerError as exc:
                self._json({"error": str(exc)}, 503)
                return
            with self.store.write() as c:
                c.execute(
                    "INSERT INTO events(ts, kind, preview_id, message) "
                    "VALUES(?,?,?,?)",
                    (now(), "manager-restart-request",
                     None, f"网页请求重启管理进程：{reply.get('old_pid')} → "
                           f"{reply.get('new_pid')}"),
                )
            self._json(reply)
            return

        if path == "/api/demo/steal-port" and config.ENABLE_DEMO_TOOLS:
            body = self._body()
            try:
                port = int(body.get("port"))
            except (TypeError, ValueError):
                self._json({"error": "缺少 port"}, 400)
                return
            if not config.FOREIGN_CONTROL_URL:
                self._json({"error": "未配置 PREVIEW_FOREIGN_CONTROL_URL"}, 503)
                return
            try:
                # The foreign process waits for the preview to let go, which
                # can take longer than a normal API call.
                reply = json.loads(
                    http_post(f"{config.FOREIGN_CONTROL_URL}/occupy",
                              json.dumps({"port": port, "label": body.get("label", "")}),
                              timeout=35.0)
                )
            except (urllib.error.URLError, OSError, ValueError) as exc:
                self._json({"error": f"外部占用服务不可用：{exc}"}, 502)
                return
            self._json({"foreign": reply})
            return

        if path == "/api/demo/release-port" and config.ENABLE_DEMO_TOOLS:
            body = self._body()
            try:
                port = int(body.get("port"))
            except (TypeError, ValueError):
                self._json({"error": "缺少 port"}, 400)
                return
            if not config.FOREIGN_CONTROL_URL:
                self._json({"error": "未配置 PREVIEW_FOREIGN_CONTROL_URL"}, 503)
                return
            try:
                reply = json.loads(
                    http_post(f"{config.FOREIGN_CONTROL_URL}/release",
                              json.dumps({"port": port}))
                )
            except (urllib.error.URLError, OSError, ValueError) as exc:
                self._json({"error": f"外部占用服务不可用：{exc}"}, 502)
                return
            self._json({"foreign": reply})
            return

        self._json({"error": "not found"}, 404)

    # -- payload ------------------------------------------------------------
    def state_payload(self):
        rows = self.store.conn.execute(
            "SELECT * FROM previews ORDER BY id DESC LIMIT 80"
        ).fetchall()
        listeners = procs.listening_ports()
        previews = [preview_view(self.store, r, listeners) for r in rows]
        host = config.PUBLIC_HOST
        return {
            "previews": previews,
            "manager": manager_status(self.store),
            "now": now(),
            "public_host": host,
            "runner": runner_status(),
            "demo_tools": config.ENABLE_DEMO_TOOLS,
            "restart_tool": config.ENABLE_DEMO_TOOLS
            and os.path.exists(config.CONTROL_SOCKET),
            "port_claims": len(self.store.claimed_ports()),
            "port_range": [config.PORT_MIN, config.PORT_MAX],
            "default_ttl": config.DEFAULT_TTL_SECONDS,
            "max_ttl": config.MAX_TTL_SECONDS,
        }


def runner_status():
    try:
        reply = runner_call("PING", timeout=3)
        return {"alive": bool(reply.get("ok")), "pid": reply.get("pid"),
                "children": reply.get("children")}
    except RunnerError:
        return {"alive": False}


def control_call(cmd: str, timeout: float = 25.0):
    """Talk to the supervisor (which owns the manager process)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(config.CONTROL_SOCKET)
        sock.sendall(json.dumps({"cmd": cmd}).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise RunnerError(f"平台监督进程不可用（{exc}）") from exc
    except socket.timeout as exc:
        raise RunnerError("平台监督进程响应超时") from exc
    finally:
        sock.close()
    return _parse_reply(buf, "监督进程")


def http_post(url: str, body: str, timeout: float = 5.0) -> str:
    if not _URL_RE.match(url):
        raise ValueError(f"refusing a non-http control URL: {url!r}")
    req = urllib.request.Request(
        url, data=body.encode(), headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode()


def main() -> int:
    store = Store(config.DB_PATH)
    web_identity(store)
    Handler.store = store
    server = ThreadingHTTPServer((config.HOST, config.PORT), Handler)
    server.daemon_threads = True
    print(f"web: listening on http://{config.HOST}:{config.PORT} "
          f"(public host {config.PUBLIC_HOST})", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
