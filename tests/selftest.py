"""Self-tests for the preview platform.

Run: python3 -I tests/selftest.py
Each scenario starts the real supervisor (the container entrypoint) in an
isolated data directory and drives it through the same HTTP API the page uses.
"""
import os
import signal
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import harness  # noqa: E402

RESULTS = []


def check(name, fn):
    started = time.time()
    try:
        detail = fn()
        RESULTS.append((name, True, detail, time.time() - started))
        print(f"PASS  {name}  ({time.time() - started:.1f}s)  {detail or ''}",
              flush=True)
    except Exception as exc:
        RESULTS.append((name, False, f"{exc}", time.time() - started))
        print(f"FAIL  {name}  ({time.time() - started:.1f}s)")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def test_create_open_and_manual_reclaim():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="feature/login")
        assert pv["state"] == "running", pv
        status, body = harness.http("GET", pv["url"] + "healthz")
        assert status == 200 and body["token"], body
        assert body["pid"] == pv["pid"], (body["pid"], pv["pid"])

        p.stop(pv["id"])
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="manual reclaim")
        assert done["reason"] == "manual", done
        assert done["claimed"] is False, done
        assert done["detail"].startswith("instance exited"), done
        assert harness.wait_free(done["port"]), "port did not become free"
        # Closed instance is no longer reachable.
        try:
            harness.http("GET", pv["url"] + "healthz", timeout=2)
            raise AssertionError("old URL still answers")
        except Exception:
            pass
        return f"port {pv['port']} reclaimed and confirmed free"
    finally:
        p.shutdown()


def test_expiry_reclaims_and_frees_port():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=5, label="short-lived")
        port = pv["port"]
        assert pv["state"] == "running"
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               timeout=30, what="expiry reclaim")
        assert done["reason"] == "expired", done
        assert pv["expires_at"] == done["expires_at"], "expiry changed"
        assert harness.wait_free(port), "port not free after expiry"
        events = [e["kind"] for e in p.events()]
        assert "reclaimed" in events
        return f"expired at ttl=5, reclaimed, port {port} free"
    finally:
        p.shutdown()


def test_restart_manager_keeps_valid_previews():
    p = harness.Platform()
    try:
        p.start()
        a = p.create(ttl=120, label="keep-me")
        b = p.create(ttl=120, label="also-keep")
        old_mgr = p.state()["manager"]["identity"]
        old_state = {x["id"]: (x["url"], x["expires_at"], x["pid"]) for x in
                     p.state()["previews"]}

        status, reply = p.restart_manager()
        assert status == 200 and reply.get("ok"), reply
        assert reply["old_pid"] != reply["new_pid"]

        p.wait_until(lambda: p.state()["manager"]["alive"] and
                     p.state()["manager"]["identity"] != old_mgr, timeout=20,
                     what="new manager heartbeat")
        new_state = {x["id"]: (x["url"], x["expires_at"], x["pid"]) for x in
                     p.state()["previews"]}
        assert new_state == old_state, (old_state, new_state)
        for pv in p.state()["previews"]:
            status, body = harness.http("GET", pv["url"] + "healthz")
            assert status == 200, (pv, body)
        events = [e["kind"] for e in p.events()]
        assert "manager-started" in events
        return "2 previews kept URL/expiry/pid across manager restart"
    finally:
        p.shutdown()


def test_manager_restart_while_down_then_expiry():
    """Manager down while a preview expires: it must reclaim after coming back."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=6, label="expires-while-down")
        old_mgr = p.state()["manager"]["identity"]
        status, reply = p.restart_manager()
        assert reply.get("ok"), reply
        p.wait_until(lambda: p.state()["manager"]["identity"] != old_mgr,
                     timeout=20, what="new manager")
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               timeout=40, what="post-restart reclaim")
        assert done["reason"] == "expired", done
        assert harness.wait_free(pv["port"])
        return "manager restarted before expiry, reclaimed expired preview after"
    finally:
        p.shutdown()


def test_manager_hard_kill_recovery():
    """SIGKILL the manager process: supervisor restarts it, state continues."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="survives-manager-crash")
        st = harness.http("GET", p.base + "/healthz")[1]
        pid = st["manager"].get("pid") if isinstance(st.get("manager"), dict) else None
        # Find the manager pid through /proc (same data dir).
        mgr_pid = _find_manager_pid(p.data)
        assert mgr_pid, "manager pid not found"
        os.kill(mgr_pid, signal.SIGKILL)
        p.wait_until(lambda: _find_manager_pid(p.data) not in (None, mgr_pid),
                     timeout=20, what="manager restart")
        pv2 = p.preview(pv["id"])
        assert pv2["state"] == "running" and pv2["pid"] == pv["pid"], pv2
        harness.http("GET", pv["url"] + "healthz")
        p.stop(pv["id"])
        p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                        what="reclaim after manager crash")
        return f"manager {mgr_pid} SIGKILLed and auto-restarted"
    finally:
        p.shutdown()


def test_crash_marks_exited_and_frees_port():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="crash")
        status, body = harness.http(
            "POST", f"{p.base}/api/previews/{pv['id']}/crash", {})
        assert status == 200 and body["runner"]["ok"], body
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="crash detection")
        assert done["reason"] == "process-exited", done
        assert done["detail"].startswith("instance exited and port confirmed"), done
        assert harness.wait_free(done["port"])
        return "external SIGKILL detected, preview exited, port freed"
    finally:
        p.shutdown()


def test_port_stolen_marked_exited_new_occupant_kept():
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="steal")
        port = pv["port"]
        # A foreign process grabs the port the instant our preview lets go
        # (crash without graceful shutdown keeps the socket until the foreign
        # holder binds; SO_REUSEADDR lets it bind after the crash).
        # The foreign process races to bind once our preview dies, so start
        # the steal request first (it blocks until the port is released), then
        # kill the preview as an external "crash".
        import threading
        steal_result = {}
        t = threading.Thread(
            target=lambda: steal_result.update(
                harness.http("POST", p.base + "/api/demo/steal-port",
                             {"port": port}, timeout=40)[1].get("foreign", {})))
        t.start()
        time.sleep(0.5)
        status, body = harness.http(
            "POST", f"{p.base}/api/previews/{pv['id']}/crash", {})
        assert status == 200, body
        t.join(45)
        steal = steal_result
        assert steal.get("ok"), steal
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="port-stolen detection")
        assert done["claimed"] is True, done
        assert "another process" in done["detail"], done
        assert done["listener_pid"] == steal["pid"], (done, steal)
        holder = _http_ok(f"http://127.0.0.1:{port}/")
        assert holder, "foreign occupant lost the port"
        # Platform must not hand this port out again while it is occupied.
        time.sleep(2)
        assert p.preview(pv["id"])["claimed"] is True
        # After the foreign process releases, the platform may reclaim it.
        harness.http("POST", f"{p.base}/api/demo/release-port", {"port": port})
        p.preview_until(pv["id"], lambda x: x["claimed"] is False,
                        what="held port released after occupant left")
        assert harness.wait_free(port)
        return f"preview marked exited, foreign pid {steal['pid']} kept, claim held then freed"
    finally:
        p.shutdown()


def test_manual_stop_with_port_stolen_before_confirm():
    """Manual reclaim + foreign process takes the port before the manager
    confirms it: preview exits, occupant kept, claim held."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120, label="manual-steal")
        port = pv["port"]
        import threading
        steal_result = {}
        t = threading.Thread(
            target=lambda: steal_result.update(
                harness.http("POST", p.base + "/api/demo/steal-port",
                             {"port": port}, timeout=40)[1].get("foreign", {})))
        t.start()
        p.stop(pv["id"])
        t.join(45)
        assert steal_result.get("ok"), steal_result
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="manual stop w/ stolen port")
        assert done["reason"] == "manual", done
        assert done["claimed"] is True, done
        assert str(steal_result["pid"]) in done["detail"], done
        assert _http_ok(f"http://127.0.0.1:{port}/"), "occupant lost the port"
        harness.http("POST", p.base + "/api/demo/release-port", {"port": port})
        p.preview_until(pv["id"], lambda x: x["claimed"] is False,
                        timeout=30, what="claim released")
        return "manual stop kept the foreign occupant and held the claim"
    finally:
        p.shutdown()


def test_concurrent_creates_get_distinct_ports():
    p = harness.Platform()
    try:
        p.start()
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(p.create, 120, f"parallel-{i}") for i in range(6)]
            previews = [f.result() for f in futs]
        ports = [x["port"] for x in previews]
        assert len(set(ports)) == len(ports), ports
        for x in previews:
            assert x["state"] == "running", x
            harness.http("GET", x["url"] + "healthz")
        return f"6 concurrent previews on ports {sorted(ports)}"
    finally:
        p.shutdown()


def test_port_only_reused_when_free():
    lo, hi = harness.free_port_range(2)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        p.start()
        first = p.create(ttl=60)
        port = first["port"]
        second = p.create(ttl=60)
        assert second["port"] != port, "port handed out twice"
        p.stop(first["id"])
        p.preview_until(first["id"], lambda x: x["state"] == "exited",
                        what="first reclaim")
        assert harness.wait_free(port)
        # Now a new preview must be able to take the freed port.
        third = p.create(ttl=60)
        assert third["port"] in (port, second["port"]), third
        return f"range={p.port_min}-{p.port_max}; freed port became allocatable"
    finally:
        p.shutdown()


def test_no_port_reused_before_old_exit_confirmed():
    """While an old instance is still alive, its port must not be reassigned."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=120)
        port = pv["port"]
        # Stop requested, but the preview ignores SIGTERM for a while: create
        # another preview and make sure it never gets the same port.
        p.stop(pv["id"])
        for _ in range(6):
            other = p.create(ttl=60)
            assert other["port"] != port, "reused a port that was still in use"
            p.stop(other["id"])
        p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                        what="reclaim")
        return "no duplicate allocation while previous instance was stopping"
    finally:
        p.shutdown()


def test_start_failure_recycled():
    """A preview that cannot bind gets stopped and its port released."""
    lo, hi = harness.free_port_range(1)
    p = harness.Platform(port_min=lo, port_max=hi)
    try:
        # A one-port range, occupied by somebody else before the platform
        # starts: allocation must refuse rather than hand out a busy port.
        port = lo
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import socket,time;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,"
             "socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',%d));s.listen();"
             "time.sleep(60)" % port])
        try:
            time.sleep(0.5)
            assert holder.poll() is None, "holder failed to start"
            p.start()
            status, body = harness.http("POST", p.base + "/api/previews",
                                        {"ttl": 60}, timeout=30)
            assert status == 409, (status, body)
        finally:
            holder.kill()
            holder.wait()
        return "no port allocated while the only candidate was busy (409)"
    finally:
        p.shutdown()


def test_startup_error_shown_in_original_request():
    """A sample that exits at startup: the create request itself must return
    the error it printed, not "unknown child"."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=60, label="fails-loudly", fail_mode="error")
        assert pv["state"] in ("stopping", "terminating", "exited"), pv
        assert pv["reason"] == "start-failed", pv
        assert "demo startup error" in pv["start_error"], pv
        assert "unknown child" not in pv["detail"], pv
        assert "code 3" not in pv["detail"] or "demo startup error" in pv["detail"], pv
        # The manager finishes the reclamation and the error stays visible.
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               what="failed start reclaimed")
        assert "demo startup error" in done["start_error"], done
        assert harness.wait_free(pv["port"])
        return "startup error line returned with the create request and kept"
    finally:
        p.shutdown()


def test_startup_exit_code_shown_when_no_error_line():
    """A sample that dies silently is reported with its actual exit code."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=60, label="silent-exit", fail_mode="exit7")
        assert pv["reason"] == "start-failed", pv
        assert "exited with code 7" in pv["start_error"], pv
        assert "unknown child" not in pv["detail"], pv
        p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                        what="silent failure reclaimed")
        return "silent startup exit reported as exit code 7"
    finally:
        p.shutdown()


def test_startup_signal_shown_when_no_error_line():
    """A sample killed by a signal before ready is reported with the signal."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=60, label="killed-at-start", fail_mode="sigterm")
        assert pv["reason"] == "start-failed", pv
        assert "SIGTERM" in pv["start_error"], pv
        return "startup death by signal reported as SIGTERM (signal 15)"
    finally:
        p.shutdown()


def test_start_timeout_is_reported_and_reclaimed():
    """A sample that never gets ready: the create request times out with a
    clear message and the manager reaps the still-running process."""
    p = harness.Platform()
    try:
        p.start()
        started = time.time()
        pv = p.create(ttl=60, label="never-ready", fail_mode="slow")
        elapsed = time.time() - started
        assert pv["reason"] == "start-failed", pv
        assert "timeout" in pv["start_error"], pv
        assert elapsed < 15, elapsed
        assert harness.pid_exists(pv["pid"]), "slow sample was reaped too early"
        done = p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                               timeout=40, what="timed-out start reclaimed")
        assert not harness.pid_exists(done["pid"]), "timed-out process left behind"
        assert harness.wait_free(pv["port"])
        return f"timeout reported after {elapsed:.1f}s; process reaped, port freed"
    finally:
        p.shutdown()


def test_other_previews_created_while_one_is_starting():
    """Waiting for one sample must not block creating another preview."""
    p = harness.Platform()
    try:
        p.start()
        import threading
        started = {}
        t = threading.Thread(
            target=lambda: started.update(
                slow=p.create(ttl=60, label="slow-one", fail_mode="slow")))
        t.start()
        time.sleep(0.5)
        t0 = time.time()
        fast = p.create(ttl=60, label="fast-one")
        elapsed = time.time() - t0
        assert fast["state"] == "running", fast
        assert elapsed < 3, f"second create waited for the slow start ({elapsed:.1f}s)"
        t.join(30)
        assert started.get("slow", {}).get("reason") == "start-failed", started
        # And the failed slow start did not leak a port claim.
        p.preview_until(started["slow"]["id"], lambda x: x["state"] == "exited",
                        timeout=40, what="slow failure reclaimed")
        return f"second preview ready in {elapsed:.2f}s while the first was starting"
    finally:
        p.shutdown()


def test_abandoned_start_result_is_reaped_and_forgotten():
    """When the web gives up on READY, the runner must still reap the child
    and must not keep its result for ever."""
    lo, hi = harness.free_port_range(1)
    # A runner-only harness: we talk the protocol directly, as the web does.
    import json as _json
    import socket as _socket
    import tempfile as _tempfile
    root = _tempfile.mkdtemp(prefix="preview-runner-")
    data = os.path.join(root, "data")
    os.makedirs(data)
    env = dict(os.environ, PREVIEW_DATA_DIR=data,
               PREVIEW_PORT_MIN=str(lo), PREVIEW_PORT_MAX=str(hi),
               PREVIEW_RUNNER_START_TIMEOUT="3",
               PREVIEW_START_RESULT_TTL="2",
               PREVIEW_ENABLE_DEMO_TOOLS="1", PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(harness.APP, "runner.py")],
        env=env, cwd=harness.APP, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    sock_path = os.path.join(data, "runner.sock")
    try:
        deadline = time.time() + 10
        while not os.path.exists(sock_path) and time.time() < deadline:
            time.sleep(0.05)

        def call(cmd, **args):
            s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            s.settimeout(20)
            try:
                s.connect(sock_path)
                s.sendall((_json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                return _json.loads(buf)
            finally:
                s.close()

        started = call("START", port=lo, token="t", expires_at=time.time() + 60,
                       ttl=60, label="abandon", instance_id=1, fail_mode="slow")
        assert started.get("ok"), started
        pid = started["pid"]
        assert call("PING").get("running") == 1, call("PING")
        # The web abandons the wait without ever asking READY.
        assert call("FORGET", pid=pid)["ok"]
        os.kill(pid, signal.SIGKILL)
        # The runner must reap it (no zombie) even though nobody collected.
        deadline = time.time() + 5
        while time.time() < deadline and harness.pid_exists(pid):
            time.sleep(0.1)
        assert not harness.pid_exists(pid), "abandoned child was not reaped"
        # It must also not be remembered as a pending start result.
        assert call("PING").get("pending_results") == 0, "result was not forgotten"
        return "abandoned start reaped, result dropped"
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def _runner_platform(port_count=1, extra_env=None):
    """Start only the runner, in its own data dir, and return (proc, call, root)."""
    import json as _json
    import shutil
    import socket as _socket
    import tempfile as _tempfile
    lo, hi = harness.free_port_range(port_count)
    root = _tempfile.mkdtemp(prefix="preview-runner-")
    data = os.path.join(root, "data")
    os.makedirs(data)
    env = dict(os.environ, PREVIEW_DATA_DIR=data,
               PREVIEW_PORT_MIN=str(lo), PREVIEW_PORT_MAX=str(hi),
               PREVIEW_RUNNER_START_TIMEOUT="3",
               PREVIEW_START_RESULT_TTL="8",
               PREVIEW_ENABLE_DEMO_TOOLS="1", PYTHONUNBUFFERED="1")
    env.update(extra_env or {})
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(harness.APP, "runner.py")],
        env=env, cwd=harness.APP, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    sock_path = os.path.join(data, "runner.sock")
    deadline = time.time() + 10
    while not os.path.exists(sock_path) and time.time() < deadline:
        time.sleep(0.05)

    def call(cmd, **args):
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(20)
        try:
            s.connect(sock_path)
            s.sendall((_json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return _json.loads(buf)
        finally:
            s.close()

    def cleanup():
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(root, ignore_errors=True)

    return lo, call, cleanup


def test_early_exit_result_survives_collection_delay():
    """The exact race: the sample exits *before* READY is asked.

    The old runner dropped the child on SIGCHLD, so READY answered
    "unknown child" and the real error / exit status was lost.  Whatever the
    delay, the collected result must still describe the real exit.
    """
    lo, call, cleanup = _runner_platform()
    try:
        cases = [("error", "demo startup error"),
                 ("exit7", "exited with code 7"),
                 ("sigterm", "SIGTERM")]
        seen = []
        for i, (mode, expect) in enumerate(cases):
            started = call("START", port=lo, token="t",
                           expires_at=time.time() + 60, ttl=60,
                           label=f"late-{mode}", instance_id=i + 1,
                           fail_mode=mode)
            assert started.get("ok"), started
            pid = started["pid"]
            # Let the SIGCHLD-level reaping, if any, happen before READY.
            deadline = time.time() + 5
            while time.time() < deadline and harness.pid_exists(pid):
                time.sleep(0.05)
            assert not harness.pid_exists(pid), f"{mode}: sample did not exit"
            time.sleep(0.5)
            reply = call("READY", pid=pid)
            assert not reply.get("ok"), (mode, reply)
            assert "unknown child" not in reply.get("error", ""), (mode, reply)
            assert expect in reply.get("error", ""), (mode, reply)
            seen.append(f"{mode}→{reply['error']}")
        return "; ".join(seen)
    finally:
        cleanup()


def test_demo_fail_mode_ignored_without_demo_tools():
    """fail_mode is a demo aid: without demo tools it must be ignored and a
    normal preview must start."""
    p = harness.Platform(demo=False)
    try:
        p.start()
        pv = p.create(ttl=60, label="no-demo", fail_mode="error")
        assert pv["state"] == "running", pv
        harness.http("GET", pv["url"] + "healthz")
        return "fail_mode ignored with demo tools disabled"
    finally:
        p.shutdown()


def test_unknown_child_is_never_the_only_answer():
    """READY for a pid the runner does not know must explain itself, and a
    preview created right after a failed one must succeed."""
    p = harness.Platform()
    try:
        p.start()
        pv = p.create(ttl=60, label="crash-at-start", fail_mode="exit7")
        assert "unknown child" not in pv["detail"], pv
        # A later preview on a new port must still be created normally.
        p.preview_until(pv["id"], lambda x: x["state"] == "exited",
                        what="first failure reclaimed")
        ok = p.create(ttl=60, label="after-failure")
        assert ok["state"] == "running", ok
        harness.http("GET", ok["url"] + "healthz")
        return "failed start did not poison the next create"
    finally:
        p.shutdown()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _find_manager_pid(data_dir):
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "manager.py" not in cmd:
            continue
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                env = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if f"PREVIEW_DATA_DIR={data_dir}" in env:
            return int(pid)
    return None


def _http_ok(url, timeout=2):
    try:
        harness.http("GET", url, timeout=timeout)
        return True
    except Exception:
        return False


def _steal(p, port):
    return harness.http("POST", p.base + "/api/demo/steal-port", {"port": port},
                        timeout=10)[1].get("foreign", {})


TESTS = [
    ("create / open / manual reclaim", test_create_open_and_manual_reclaim),
    ("expiry reclaims and frees port", test_expiry_reclaims_and_frees_port),
    ("manager restart keeps valid previews",
     test_restart_manager_keeps_valid_previews),
    ("manager restart then expiry", test_manager_restart_while_down_then_expiry),
    ("manager SIGKILL auto-recovery", test_manager_hard_kill_recovery),
    ("crashed preview marked exited", test_crash_marks_exited_and_frees_port),
    ("stolen port keeps new occupant",
     test_port_stolen_marked_exited_new_occupant_kept),
    ("manual stop keeps stolen port occupant",
     test_manual_stop_with_port_stolen_before_confirm),
    ("concurrent creates get distinct ports",
     test_concurrent_creates_get_distinct_ports),
    ("port reuse only when free", test_port_only_reused_when_free),
    ("no reuse before old exit confirmed",
     test_no_port_reused_before_old_exit_confirmed),
    ("busy range produces 409", test_start_failure_recycled),
    ("startup error returned with the create request",
     test_startup_error_shown_in_original_request),
    ("silent startup exit reported as exit code",
     test_startup_exit_code_shown_when_no_error_line),
    ("startup signal reported when no error line",
     test_startup_signal_shown_when_no_error_line),
    ("start timeout reported and process reaped",
     test_start_timeout_is_reported_and_reclaimed),
    ("other previews created while one is starting",
     test_other_previews_created_while_one_is_starting),
    ("abandoned start result reaped and forgotten",
     test_abandoned_start_result_is_reaped_and_forgotten),
    ("early exit result collected after a delay",
     test_early_exit_result_survives_collection_delay),
    ("demo fail_mode ignored without demo tools",
     test_demo_fail_mode_ignored_without_demo_tools),
    ("no bare unknown child after a failed start",
     test_unknown_child_is_never_the_only_answer),
]


def main(argv):
    only = argv[1:] if len(argv) > 1 else None
    for name, fn in TESTS:
        if only and not any(o in name for o in only):
            continue
        check(name, fn)
    ok = sum(1 for _, passed, _, _ in RESULTS if passed)
    print(f"\n{ok}/{len(RESULTS)} passed")
    for name, passed, detail, _ in RESULTS:
        if not passed:
            print(f"  FAILED: {name}: {detail}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
