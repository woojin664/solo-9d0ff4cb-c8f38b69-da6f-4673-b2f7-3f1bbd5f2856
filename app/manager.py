#!/usr/bin/env python3
"""Reclaim manager.

Owns every destructive action: expiry, manual stop, SIGTERM/SIGKILL and the
final decision about a preview's port.  It runs as its own process in its own
container, separate from the web UI and from the runner that spawns previews,
so stopping/restarting it never touches a running preview.  On startup it
re-reads the database and:

  * leaves valid previews untouched (same address, same ``expires_at``);
  * resumes every preview that expired while it was down, plus every preview
    whose reclamation had not finished;
  * records a ``manager-started`` event shown on the demo page.

Invariants:
  * A port claim is released only after the old instance is proven gone (pid +
    process start time, or no listener at all) AND the port is proven free.
  * A preview is only marked ``exited`` after that proof.  If another process
    listens on the port, the preview is marked exited, the claim is kept, and
    the new listener is never signalled.
"""
import os
import signal
import socket
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import procs  # noqa: E402
from store import Store, now  # noqa: E402

IDENT = f"mgr-{socket.gethostname()}-{os.getpid()}-{int(time.time())}"


class Manager:
    def __init__(self, store: Store):
        self.store = store
        self.identity = IDENT
        self.running = True

    # ------------------------------------------------------------------ meta
    def startup(self):
        self.store.update_meta(
            manager_identity=self.identity,
            manager_pid=os.getpid(),
            manager_started_at=now(),
            manager_heartbeat=now(),
        )
        rows = self.store.conn.execute(
            "SELECT id, state, expires_at FROM previews WHERE state != 'exited'"
        ).fetchall()
        live = [r for r in rows if r["state"] in ("starting", "running")]
        pending = [r for r in rows if r["state"] in ("stopping", "terminating")]
        valid = [r for r in live if r["expires_at"] > now()]
        expired = [r for r in live if r["expires_at"] <= now()]
        self._event(
            "manager-started",
            None,
            f"管理进程启动：{len(valid)} 个有效预览保持不变，"
            f"{len(expired)} 个已到期待回收，{len(pending)} 个上次未收完；"
            f"当前预留端口 {len(self.store.claimed_ports())} 个",
        )
        print(
            f"manager {self.identity}: {len(valid)} valid, {len(expired)} expired, "
            f"{len(pending)} unfinished",
            flush=True,
        )

    def heartbeat_loop(self):
        while self.running:
            try:
                self.store.set_meta("manager_heartbeat", now())
            except Exception:
                time.sleep(1.0)
            time.sleep(config.HEARTBEAT_INTERVAL_SECONDS)

    # ------------------------------------------------------------------ loop
    def run(self):
        self.startup()
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        while self.running:
            try:
                self.tick()
            except Exception:
                sys.stderr.write("manager tick failed:\n" + traceback.format_exc())
            time.sleep(max(0.2, config.RECONCILE_INTERVAL_SECONDS))

    def tick(self):
        self._sweep_claims()
        rows = self.store.conn.execute(
            "SELECT * FROM previews WHERE state != 'exited' ORDER BY id"
        ).fetchall()
        for row in rows:
            try:
                self.handle(row)
            except Exception:
                sys.stderr.write(
                    f"manager: preview {row['id']} failed:\n" + traceback.format_exc()
                )

    def _sweep_claims(self):
        """Release claims that can never be handed out again.

        Two cases:
          * the preview row behind a claim is gone (crash mid-create);
          * the preview exited but its port was held because another process
            had taken it -- once that occupant is gone the port is free again.
        In both cases the port is re-checked from scratch before the claim is
        dropped; an occupied port keeps its claim.
        """
        with self.store.write() as c:
            rows = c.execute(
                "SELECT pc.port, pc.preview_id, pc.hold_reported, "
                "p.id AS p_id, p.state AS p_state "
                "FROM port_claims pc LEFT JOIN previews p ON p.id = pc.preview_id "
                "WHERE p.id IS NULL OR p.state = 'exited'"
            ).fetchall()
            for row in rows:
                listening, owner = procs.port_listener(row["port"])
                holder = f"pid {owner}" if owner is not None else "未知进程"
                if listening:
                    if not row["hold_reported"]:
                        c.execute(
                            "UPDATE port_claims SET hold_reported = 1 WHERE port = ?",
                            (row["port"],))
                        self._event(
                            "port-held", row["preview_id"],
                            f"端口 {row['port']} 仍被 {holder} 占用，继续保留，不分配", c)
                    continue
                if procs.port_free(row["port"]):
                    c.execute("DELETE FROM port_claims WHERE port = ?",
                              (row["port"],))
                    self._event(
                        "reclaimed", row["preview_id"],
                        f"端口 {row['port']} 已确认空闲，释放预留，可再次分配", c)

    # --------------------------------------------------------------- helpers
    def _event(self, kind, preview_id, message, conn=None):
        def write(c):
            c.execute(
                "INSERT INTO events(ts, kind, preview_id, message) VALUES(?,?,?,?)",
                (now(), kind, preview_id, message),
            )

        if conn is not None:
            write(conn)
        else:
            with self.store.write() as c:
                write(c)

    def _claim_lease(self, preview_id, states):
        """Take / renew the reap lease.  Returns a fresh row or None."""
        with self.store.write() as c:
            row = c.execute(
                "SELECT * FROM previews WHERE id = ?", (preview_id,)
            ).fetchone()
            if row is None or row["state"] not in states:
                return None
            owner = row["reap_owner"]
            lease = row["reap_lease_until"] or 0
            if owner and owner != self.identity and lease > now():
                return None
            c.execute(
                "UPDATE previews SET reap_owner = ?, reap_lease_until = ?, "
                "updated_at = ? WHERE id = ? AND state = ?",
                (self.identity, now() + config.REAP_LEASE_SECONDS, now(),
                 preview_id, row["state"]),
            )
            return c.execute(
                "SELECT * FROM previews WHERE id = ?", (preview_id,)
            ).fetchone()

    def _update(self, row, **fields):
        """Conditional update from the state the decision was based on."""
        if not fields:
            return False
        fields["updated_at"] = now()
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.store.write() as c:
            cur = c.execute(
                f"UPDATE previews SET {sets} WHERE id = ? AND state = ?",
                (*fields.values(), row["id"], row["state"]),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------ per-preview
    def handle(self, row):
        state = row["state"]
        if state == "running":
            if row["expires_at"] <= now():
                self._begin_stop(row, "expired")
            elif row["pid"] is not None and not procs.pid_matches(
                row["pid"], row["pid_start"]
            ):
                self._begin_verify(row, "process-exited")
            else:
                return
            row = self.store.preview(row["id"])
            if row is None:
                return

        if row["state"] == "starting":
            self._handle_starting(row)
        elif row["state"] == "stopping":
            self._handle_stopping(row)
        elif row["state"] == "terminating":
            self._handle_terminating(row)

    def _handle_starting(self, row):
        # 'starting': web is between spawn and readiness.
        if row["pid"] is not None and not procs.pid_matches(row["pid"], row["pid_start"]):
            self._begin_verify(row, "process-exited")
            return
        if now() - row["created_at"] > config.START_CONFIRM_TIMEOUT_SECONDS:
            self._begin_stop(row, "start-timeout")
            fresh = self.store.preview(row["id"])
            if fresh is not None and fresh["state"] == "stopping":
                self._handle_stopping(fresh)

    def _begin_stop(self, row, reason):
        self._update(
            row,
            state="stopping",
            reason=reason,
            detail="waiting to send SIGTERM",
            stopping_at=now(),
            sigterm_at=None,
            sigkill_at=None,
            verify_at=None,
        )

    def _begin_verify(self, row, reason):
        self._update(
            row,
            state="terminating",
            reason=reason,
            detail="instance exited; waiting to confirm port",
            verify_at=now() + config.PORT_CONFIRM_DELAY_SECONDS,
            sigterm_at=None,
            sigkill_at=None,
        )

    # -- stopping: terminate a live instance -------------------------------
    def _handle_stopping(self, row):
        row = self._claim_lease(row["id"], ("stopping",))
        if row is None:
            return
        pid, started = row["pid"], row["pid_start"]

        if pid is None:
            # Web crashed between claiming the port and recording a pid.
            self._resolve_unknown_owner(row)
            return
        if not procs.pid_matches(pid, started):
            # The instance is gone; keep the reason the stop was started for.
            self._begin_verify(row, row["reason"])
            return

        # The recorded process is alive and still ours.  Timestamps live in
        # the database so a manager restart mid-stop continues where it left
        # off instead of starting over.
        if row["sigterm_at"] is None:
            delivered = procs.send_signal(pid, started, signal.SIGTERM)
            row = self.store.preview(row["id"])
            if row is None or row["state"] != "stopping":
                return
            self._update(row, sigterm_at=now(),
                         detail="SIGTERM sent" if delivered
                         else "SIGTERM failed; will escalate to SIGKILL")
            return

        if row["sigkill_at"] is None and \
                now() - row["sigterm_at"] < config.STOP_GRACE_SECONDS:
            return  # inside the grace period

        if row["sigkill_at"] is None or \
                now() - row["sigkill_at"] >= config.KILL_RETRY_SECONDS:
            procs.send_signal(pid, started, signal.SIGKILL)
            self._update(row, sigkill_at=now(),
                         detail="still alive after SIGTERM; SIGKILL sent")
            if not procs.pid_matches(pid, started):
                self._begin_verify(self.store.preview(row["id"]), row["reason"])

    def _resolve_unknown_owner(self, row):
        """No pid was recorded: decide from the port itself, never by guessing."""
        listening, owner = procs.port_listener(row["port"])
        if not listening:
            if procs.port_free(row["port"]):
                self._finalize(row, note="no process recorded; port was free")
            return
        if owner is not None and self._listener_is_ours(owner, row["id"]):
            info = procs.read_pid_info(owner)
            if info is not None:
                self._update(row, pid=owner, pid_start=info.starttime,
                             detail=f"adopted pid {owner} by instance id in argv")
                self._event("adopt", row["id"],
                            f"按命令行参数识别到端口 {row['port']} 的监听者 "
                            f"pid={owner}，继续回收")
                return
        # A listener we cannot attribute: mark exited, hold the port until it
        # disappears, so it is never handed out while occupied.
        with self.store.write() as c:
            c.execute(
                "UPDATE previews SET state = 'terminating', reason = ?, detail = ?, "
                "verify_at = ?, sigterm_at = NULL, sigkill_at = NULL, updated_at = ? "
                "WHERE id = ? AND state = 'stopping'",
                (row["reason"] or "reclaimed",
                 f"no recorded pid; port {row['port']} owned by an unattributable "
                 f"process (pid {owner if owner is not None else 'unknown'})",
                 now() + config.PORT_CONFIRM_DELAY_SECONDS, now(), row["id"]),
            )

    def _listener_is_ours(self, pid, preview_id):
        info = procs.read_pid_info(pid)
        return bool(
            info
            and config.MOCK_PREVIEW in info.cmdline
            and f"--instance-id {preview_id} " in (info.cmdline + " ")
        )

    # -- terminating: instance gone, decide the port -----------------------
    def _handle_terminating(self, row):
        row = self._claim_lease(row["id"], ("terminating",))
        if row is None:
            return
        pid = row["pid"]
        if pid is not None and procs.pid_matches(pid, row["pid_start"]):
            # It refused to die: keep re-sending SIGKILL and never release
            # the port.  (SIGKILL works even if the process was re-parented;
            # a process we may not signal at all leaves the preview here,
            # visibly unfinished, until an operator resolves it.)
            if row["sigkill_at"] is None or now() - row["sigkill_at"] >= config.KILL_RETRY_SECONDS:
                procs.send_signal(pid, row["pid_start"], signal.SIGKILL)
                self._update(row, sigkill_at=now(),
                             detail="process still alive; SIGKILL retried")
            return

        listening, owner = procs.port_listener(row["port"])
        if listening and owner is not None and self._listener_is_ours(owner, row["id"]):
            # Our instance is still listening under a different pid (e.g. the
            # pid recorded before a restart was wrong): adopt and stop it
            # rather than declaring the port free.
            info = procs.read_pid_info(owner)
            if info is None:
                return
            with self.store.write() as c:
                c.execute(
                    "UPDATE previews SET pid = ?, pid_start = ?, state = 'stopping', "
                    "sigterm_at = NULL, sigkill_at = NULL, verify_at = NULL, "
                    "updated_at = ? WHERE id = ? AND state = 'terminating'",
                    (owner, info.starttime, now(), row["id"]),
                )
            self._event("adopt", row["id"],
                        f"原实例仍以 pid={owner} 监听端口 {row['port']}，继续回收")
            return

        verify_at = row["verify_at"]
        if verify_at is None:
            self._update(row, verify_at=now() + config.PORT_CONFIRM_DELAY_SECONDS)
            return
        if now() < verify_at:
            return
        self._finalize(row)

    # -- final decision ----------------------------------------------------
    def _finalize(self, row, note=""):
        """Prove the instance gone and the port free, then release the claim.

        The port is re-checked several times over ``PORT_CONFIRM_DELAY_SECONDS``
        before release.  Anything listening there after our instance is gone is
        treated as a foreign occupant: the preview is marked exited and the
        claim is kept, so the port is never handed out while somebody else has
        it.  A preview that is somehow still listening as *ours* (recognisable
        by its instance id) is adopted instead of being declared exited.
        """
        with self.store.write() as c:
            row = c.execute(
                "SELECT * FROM previews WHERE id = ?", (row["id"],)
            ).fetchone()
            if row is None or row["state"] != "terminating":
                return
            pid = row["pid"]
            if pid is not None and procs.pid_matches(pid, row["pid_start"]):
                return  # not actually gone
            confirmations = row["confirm_count"] or 0
            listening, owner = procs.port_listener(row["port"])
            if listening and owner is not None and self._listener_is_ours(owner, row["id"]):
                info = procs.read_pid_info(owner)
                if info is None:
                    return
                c.execute(
                    "UPDATE previews SET pid = ?, pid_start = ?, state = 'stopping', "
                    "sigterm_at = NULL, sigkill_at = NULL, verify_at = NULL, "
                    "confirm_count = 0, updated_at = ? "
                    "WHERE id = ? AND state = 'terminating'",
                    (owner, info.starttime, now(), row["id"]),
                )
                self._event("adopt", row["id"],
                            f"原实例仍以 pid={owner} 监听端口 {row['port']}，继续回收")
                return
            if listening:
                detail = note or \
                    "instance exited, but the port is now used by another process"
                detail += " (holder pid not visible)" if owner is None \
                    else f" (holder pid={owner})"
                c.execute(
                    "UPDATE previews SET state = 'exited', reason = ?, detail = ?, "
                    "reclaimed_at = ?, reap_owner = NULL, reap_lease_until = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (row["reason"] or "reclaimed", detail, now(), now(), row["id"]),
                )
                self._event(
                    "port-taken", row["id"],
                    f"预览 #{row['id']}（端口 {row['port']}）已退出；端口现由"
                    f"{('pid ' + str(owner)) if owner else '未知进程'} 占用，"
                    f"保留新占用者，端口不再分配", c)
                print(f"manager: port {row['port']} taken by {owner}; preview "
                      f"{row['id']} exited, claim kept", flush=True)
                return
            if not procs.port_free(row["port"]) or \
                    confirmations + 1 < config.PORT_CONFIRM_CHECKS:
                c.execute(
                    "UPDATE previews SET confirm_count = ?, detail = ?, verify_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (confirmations + 1,
                     "instance gone; confirming the port is free",
                     now() + config.PORT_CONFIRM_DELAY_SECONDS, now(), row["id"]),
                )
                return
            c.execute(
                "UPDATE previews SET state = 'exited', reason = ?, detail = ?, "
                "reclaimed_at = ?, reap_owner = NULL, reap_lease_until = NULL, "
                "confirm_count = 0, updated_at = ? WHERE id = ?",
                (row["reason"] or "reclaimed",
                 note or "instance exited and port confirmed free", now(), now(),
                 row["id"]),
            )
            c.execute(
                "DELETE FROM port_claims WHERE port = ? AND preview_id = ?",
                (row["port"], row["id"]),
            )
            self._event(
                "reclaimed", row["id"],
                f"预览 #{row['id']} 已回收，端口 {row['port']} 确认空闲，可再次分配", c)
            print(f"manager: reclaimed preview {row['id']} port {row['port']} "
                  f"({row['reason']})", flush=True)


def main() -> int:
    store = Store(config.DB_PATH)
    manager = Manager(store)

    def stop(_sig, _frame):
        manager.running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    manager.run()
    print("manager: stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
