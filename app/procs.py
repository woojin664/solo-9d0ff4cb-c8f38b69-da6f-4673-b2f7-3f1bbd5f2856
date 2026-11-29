"""Process and socket inspection helpers.

Everything here is deliberately conservative: an operation is only reported as
safe when the evidence is positive.  "unknown" is never treated as "free".
"""
import errno
import os
import socket
import time
from typing import Optional, Tuple

PROC = "/proc"
# Overridable so the port probe can be exercised by tests; the real value is
# always "/proc" at runtime.
PROC_ROOT = os.environ.get("PREVIEW_PROC_ROOT", PROC).rstrip("/") or PROC

# TCP LISTEN state as printed in /proc/net/tcp{,6}
LISTEN_STATE = "0A"
_TCP_FILES = (f"{PROC}/net/tcp", f"{PROC}/net/tcp6")


class PidInfo:
    __slots__ = ("pid", "state", "starttime", "cmdline")

    def __init__(self, pid: int, state: str, starttime: int, cmdline: str):
        self.pid = pid
        self.state = state
        self.starttime = starttime
        self.cmdline = cmdline

    @property
    def zombie(self) -> bool:
        return self.state in ("Z", "X")

    @property
    def alive(self) -> bool:
        return not self.zombie


def read_pid_info(pid: Optional[int]) -> Optional[PidInfo]:
    """Return PidInfo for *pid* (zombies included), or None if the pid is absent."""
    if pid is None or pid <= 0:
        return None
    try:
        with open(f"{PROC}/{pid}/stat", "rb") as fh:
            raw = fh.read().decode("ascii", "replace")
    except OSError:
        return None
    # The command name is parenthesised and may contain spaces or parentheses.
    close = raw.rfind(")")
    if close < 0:
        return None
    fields = raw[close + 2:].split()
    if len(fields) < 20:
        return None
    state = fields[0]
    try:
        starttime = int(fields[19])
    except ValueError:
        return None
    try:
        with open(f"{PROC}/{pid}/cmdline", "rb") as fh:
            cmdline = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        cmdline = ""
    return PidInfo(pid, state, starttime, cmdline)


def pid_matches(pid: Optional[int], starttime: Optional[int]) -> bool:
    """True only if *pid* exists, is not a zombie, and is the same process.

    ``starttime`` (jiffies since boot) guards against pid reuse: a recycled pid
    has a different start time.
    """
    info = read_pid_info(pid)
    if info is None or not info.alive:
        return False
    if starttime is not None and info.starttime != starttime:
        return False
    return True


def wait_pid_gone(pid: Optional[int], starttime: Optional[int], timeout: float) -> bool:
    """Wait until the process is gone or is a zombie (which holds no sockets)."""
    deadline = time.monotonic() + timeout
    while True:
        info = read_pid_info(pid)
        if info is None or info.zombie:
            return True
        if starttime is not None and info.starttime != starttime:
            return True  # pid was recycled: the original is gone
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def send_signal(pid: Optional[int], starttime: Optional[int], sig: int) -> bool:
    """Signal *pid* only while it is still the same process.

    Returns True when the signal was delivered, False when the process is
    already gone or belongs to somebody else now.
    """
    if not pid_matches(pid, starttime):
        return False
    try:
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


# ---------------------------------------------------------------------------
# Listening sockets
# ---------------------------------------------------------------------------

def _iter_listening():
    for path in _TCP_FILES:
        try:
            with open(path, "r", encoding="ascii", errors="replace") as fh:
                next(fh, None)  # header
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != LISTEN_STATE:
                        continue
                    try:
                        port = int(parts[1].rsplit(":", 1)[1], 16)
                        inode = int(parts[9])
                    except (ValueError, IndexError):
                        continue
                    yield port, inode
        except OSError:
            continue


def listening_inodes_for_port(port: int) -> set:
    """Socket inodes listening on *port* on any address / address family."""
    return {inode for p, inode in _iter_listening() if p == port}


def _inode_owner_map() -> dict:
    """Map socket inode -> pid for every process whose fds are visible."""
    owners = {}
    try:
        pids = [int(p) for p in os.listdir(PROC) if p.isdigit()]
    except OSError:
        return owners
    for pid in pids:
        fd_dir = f"{PROC}/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                try:
                    inode = int(target[8:-1])
                except ValueError:
                    continue
                owners[inode] = pid
    return owners


def listening_ports() -> dict:
    """One pass over /proc: map every listening TCP port to a pid (or None).

    Building the owner map once and reusing it keeps a page refresh with many
    previews from re-reading every /proc/<pid>/fd for each port.
    """
    listening = list(_iter_listening())
    if not listening:
        return {}
    owners = _inode_owner_map()
    result = {}
    for port, inode in listening:
        pid = owners.get(inode)
        if port not in result or result[port] is None:
            result[port] = pid
    return result


def port_listener(port: int) -> Tuple[bool, Optional[int]]:
    """Return (listening, pid_or_None) for a TCP port.

    ``pid`` is None when a socket listens but its owner is not visible to us
    (e.g. a process we may not inspect).  That is *not* evidence of freedom.
    """
    inodes = listening_inodes_for_port(port)
    if not inodes:
        return False, None
    owners = _inode_owner_map()
    for inode in inodes:
        if inode in owners:
            return True, owners[inode]
    return True, None


def _bindable(family: int, host: str, port: int):
    """Try a real bind.  Returns (True|False) or None if the family is absent.

    IPv4/IPv6 availability differs between hosts: a missing address family is
    "cannot check here", not "port is busy", so it must not block allocation.
    """
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return None
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return True
    except OSError as exc:
        if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            return None  # address family not usable on this host
        return False
    finally:
        sock.close()


def bindable(port: int) -> bool:
    """A real bind on both wildcard addresses (absent families are skipped)."""
    results = [_bindable(socket.AF_INET, "0.0.0.0", port),
               _bindable(socket.AF_INET6, "::", port)]
    checked = [r for r in results if r is not None]
    return bool(checked) and all(checked)


def port_free(port: int) -> bool:
    """True only if nothing listens and a real bind succeeds.

    Both the socket tables and a bind are checked: the bind catches listeners
    whose inode is not visible through /proc/net.
    """
    listening, _pid = port_listener(port)
    if listening:
        return False
    return bindable(port)
