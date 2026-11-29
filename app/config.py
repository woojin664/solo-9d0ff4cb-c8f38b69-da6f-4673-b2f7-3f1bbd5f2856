"""Configuration read from environment variables (all optional)."""
import os


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# Ports the platform is allowed to hand out.  A private range by default so the
# platform does not fight with the kernel's ephemeral range.  Keep it in sync
# with the published range in docker-compose.yml.
PORT_MIN = _int("PREVIEW_PORT_MIN", 20000)
PORT_MAX = _int("PREVIEW_PORT_MAX", 20099)

# Default lifetime of a new preview, and the upper bound accepted from the UI.
DEFAULT_TTL_SECONDS = _int("PREVIEW_DEFAULT_TTL", 900)
MAX_TTL_SECONDS = _int("PREVIEW_MAX_TTL", 7 * 24 * 3600)
MIN_TTL_SECONDS = _int("PREVIEW_MIN_TTL", 5)

# Manager timings.
RECONCILE_INTERVAL_SECONDS = _int("PREVIEW_RECONCILE_INTERVAL", 2)
# Interval of the manager's liveness heartbeat.
HEARTBEAT_INTERVAL_SECONDS = _int("PREVIEW_HEARTBEAT_INTERVAL", 2)
# A heartbeat older than this means that process is gone.
HEARTBEAT_STALE_SECONDS = _int("PREVIEW_HEARTBEAT_STALE", 10)

# Reap lease: how long one manager may act on a preview before another manager
# (e.g. after a crash/restart) may take over.
REAP_LEASE_SECONDS = _int("PREVIEW_REAP_LEASE", 6)

# Grace period after SIGTERM before SIGKILL.
STOP_GRACE_SECONDS = _int("PREVIEW_STOP_GRACE", 5)
# Period between repeated SIGKILL attempts while the process is still alive.
KILL_RETRY_SECONDS = _int("PREVIEW_KILL_RETRY", 5)
# After the process is gone, wait this long and re-check the port before
# deciding what happened to it.  This lets a real "another process grabbed the
# port" show up before the port is recycled.  A preview that is still listening
# its own token is adopted instead of being declared exited.
PORT_CONFIRM_DELAY_SECONDS = _int("PREVIEW_PORT_CONFIRM_DELAY", 2)
# How many times the confirming re-check must agree before the port is freed.
PORT_CONFIRM_CHECKS = _int("PREVIEW_PORT_CONFIRM_CHECKS", 2)

# How long the manager waits for a preview process to show up after start.
START_CONFIRM_TIMEOUT_SECONDS = _int("PREVIEW_START_CONFIRM_TIMEOUT", 12)
# How long the runner waits for a child to report readiness.
RUNNER_START_TIMEOUT_SECONDS = _int("PREVIEW_RUNNER_START_TIMEOUT", 10)
# How long the runner keeps the early-start result (error line / exit status)
# of a child that exited before anybody collected it.  It must comfortably
# outlive the caller's wait deadline so a collect that is still waiting always
# finds the result; after this the record (and any output) is dropped.
START_RESULT_TTL_SECONDS = _int(
    "PREVIEW_START_RESULT_TTL", RUNNER_START_TIMEOUT_SECONDS + 30
)
# Upper bound on remembered start results, so a caller that starts children and
# never collects them cannot grow the runner without limit.
MAX_START_RESULTS = _int("PREVIEW_MAX_START_RESULTS", 256)

# Demo-only startup behaviours for the sample preview.  Passed through the
# runner only when PREVIEW_ENABLE_DEMO_TOOLS=1.  A "slow" sample sleeps at
# least DEMO_SLOW_SECONDS, and never less than the runner's readiness timeout.
DEMO_START_MODES = ("error", "exit7", "sigterm", "slow")
DEMO_SLOW_SECONDS = _int("PREVIEW_DEMO_SLOW", 4)

# How many candidate ports the web process tries when a race loses a port.
ALLOCATE_ATTEMPTS = _int("PREVIEW_ALLOCATE_ATTEMPTS", 8)

HOST = os.environ.get("PREVIEW_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT = _int("PREVIEW_WEB_PORT", 8080)

DATA_DIR = os.environ.get("PREVIEW_DATA_DIR", "/data").strip() or "/data"
DB_PATH = os.path.join(DATA_DIR, "preview.db")
RUNNER_SOCKET = os.environ.get(
    "PREVIEW_RUNNER_SOCKET", os.path.join(DATA_DIR, "runner.sock")
)

# Host name used to build preview URLs shown in the web UI.
PUBLIC_HOST = (
    os.environ.get("PREVIEW_PUBLIC_HOST", "").strip()
    or os.environ.get("HOSTNAME", "").strip()
    or "localhost"
)

# Demo tooling (crash a preview / let a foreign process steal its port) is
# disabled unless explicitly enabled.
ENABLE_DEMO_TOOLS = os.environ.get("PREVIEW_ENABLE_DEMO_TOOLS", "0").strip() == "1"
FOREIGN_PORT = _int("PREVIEW_FOREIGN_PORT", 18080)
FOREIGN_CONTROL_URL = (
    os.environ.get("PREVIEW_FOREIGN_CONTROL_URL", "").strip().rstrip("/")
    or f"http://127.0.0.1:{FOREIGN_PORT}"
)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
MOCK_PREVIEW = os.path.join(APP_DIR, "mock_preview.py")
CONTROL_SOCKET = os.path.join(DATA_DIR, "control.sock")
