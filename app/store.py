"""SQLite persistence shared by the web, runner and manager processes.

The web process creates previews and records stop requests.  The runner starts
preview processes and records their pid.  The manager owns reclamation.  They
coordinate only through this database, and every check-then-act on a port or a
preview runs inside ``BEGIN IMMEDIATE`` so the resource cannot be used twice.
"""
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS previews (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    port             INTEGER NOT NULL,
    pid              INTEGER,
    pid_start        INTEGER,
    token            TEXT NOT NULL DEFAULT '',
    label            TEXT NOT NULL DEFAULT '',
    ttl_seconds      INTEGER NOT NULL,
    created_at       REAL NOT NULL,
    started_at       REAL,
    expires_at       REAL NOT NULL,
    state            TEXT NOT NULL CHECK (state IN
                         ('starting','running','stopping','terminating','exited')),
    reason           TEXT NOT NULL DEFAULT '',
    detail           TEXT NOT NULL DEFAULT '',
    start_error      TEXT NOT NULL DEFAULT '',
    stopping_at      REAL,
    sigterm_at       REAL,
    sigkill_at       REAL,
    verify_at        REAL,
    confirm_count    INTEGER NOT NULL DEFAULT 0,
    reclaimed_at     REAL,
    reap_owner       TEXT,
    reap_lease_until REAL,
    updated_at       REAL NOT NULL
);

-- One row per port the platform reserves.  A claim outlives the preview
-- process: it is removed only after the old instance is proven gone AND the
-- port is proven free.  If another process took the port, the claim is kept
-- (so allocation never assigns it) until that listener disappears.
CREATE TABLE IF NOT EXISTS port_claims (
    port          INTEGER PRIMARY KEY,
    preview_id    INTEGER,
    claimed_at    REAL NOT NULL,
    hold_reported INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS previews_state_idx ON previews(state);
CREATE INDEX IF NOT EXISTS previews_expires_idx ON previews(expires_at);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,
    preview_id INTEGER,
    message    TEXT NOT NULL
);
"""

ACTIVE_STATES = ("starting", "running", "stopping", "terminating")
RECLAIM_STATES = ("starting", "running", "stopping", "terminating")
TERMINAL_STATES = ("exited",)


def now() -> float:
    return time.time()


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = self._connect()
        # Several processes may initialize at the same time on a fresh volume.
        deadline = time.monotonic() + 15
        while True:
            try:
                conn.executescript(SCHEMA)
                self._migrate(conn)
                conn.commit()
                break
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        self._local.conn = conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add columns introduced after a database volume was first created."""
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(previews)")}
        if "start_error" not in columns:
            conn.execute(
                "ALTER TABLE previews ADD COLUMN start_error TEXT NOT NULL DEFAULT ''"
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,  # explicit transactions only
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    # -- transactions --------------------------------------------------------
    def read(self):
        return _Tx(self.conn, write=False)

    def write(self):
        return _Tx(self.conn, write=True)

    # -- meta ----------------------------------------------------------------
    def get_meta(self, key: str):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value) -> None:
        with self.write():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def update_meta(self, **values) -> None:
        with self.write():
            for key, value in values.items():
                self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )

    def preview(self, preview_id: int):
        return self.conn.execute(
            "SELECT * FROM previews WHERE id = ?", (preview_id,)
        ).fetchone()

    def claimed_ports(self) -> set:
        return {r["port"] for r in self.conn.execute("SELECT port FROM port_claims")}


class _Tx:
    def __init__(self, conn: sqlite3.Connection, write: bool):
        self.conn = conn
        self.write = write

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE" if self.write else "BEGIN")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False
