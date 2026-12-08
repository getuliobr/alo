"""CLI side: talk to the daemon over its Unix socket, starting it if needed."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

from .daemon import LOG, SOCK
from .common import STATE_DIR

START_TIMEOUT = 60


def _connect(timeout: float | None) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(SOCK))
    return s


def daemon_running() -> bool:
    try:
        _connect(2).close()
        return True
    except OSError:
        return False


# Started through a short-lived middle process, so the daemon is reparented to launchd and is no
# descendant of the CLI that started it. Tools that kill a command's whole process tree when they
# stop it (Claude Code's Monitor at its 30-minute expiry, a killed background shell) would
# otherwise take the daemon down with `alo events`, ending calls and pending asks.
# Prints the daemon's pid, then its exit code if it ended within 1.5 s (else nothing).
_SPAWN = """
import subprocess, sys
p = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr, start_new_session=True)
try:
    rc = p.wait(timeout=1.5)
except subprocess.TimeoutExpired:
    rc = ""
print(p.pid, rc)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _spawn_daemon(argv: list[str] | None = None) -> tuple[int, int | None]:
    """Start the daemon detached; return its pid and its exit code if it already ended."""
    argv = argv or [sys.executable, "-m", "alo", "daemon"]
    with open(LOG, "a") as logf:
        out = subprocess.run(
            [sys.executable, "-c", _SPAWN, *argv],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=logf,
            env=os.environ.copy(),
            text=True,
            timeout=15,
        ).stdout.split()
    return int(out[0]), (int(out[1]) if len(out) > 1 else None)


def ensure_daemon() -> None:
    if daemon_running():
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    pid, code = _spawn_daemon()
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if daemon_running():
            return
        # Exit 0 means another daemon instance held the lock; keep waiting for its socket.
        if code not in (None, 0):
            break
        if code is None and not _alive(pid) and not daemon_running():
            break  # it started, then died before opening its socket
        time.sleep(0.3)
    tail = ""
    try:
        tail = "\n".join(LOG.read_text().splitlines()[-15:])
    except OSError:
        pass
    raise SystemExit(f"alo daemon didn't come up. Last log lines ({LOG}):\n{tail}")


def request(req: dict, timeout: float) -> int:
    ensure_daemon()
    s = _connect(timeout)
    try:
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        print("ERROR: timed out waiting for the daemon", file=sys.stderr)
        return 1
    finally:
        s.close()
    if not buf:
        print(f"ERROR: the daemon closed the connection without answering (see {LOG})", file=sys.stderr)
        return 1
    resp = json.loads(buf)
    if resp.get("out"):
        print(resp["out"])
    return int(resp.get("code", 0))


def stop() -> int:
    if not daemon_running():
        print("not running")
        return 0
    code = request({"cmd": "stop"}, 10)
    # Wait for it to actually exit so the next command doesn't reach a daemon that's shutting down.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and (SOCK.exists() or daemon_running()):
        time.sleep(0.2)
    return code


def events() -> int:
    """Stream the user's DMs, one line each, until the daemon goes away. Made for Claude Code's Monitor."""
    ensure_daemon()
    s = _connect(None)
    s.sendall(json.dumps({"cmd": "events"}).encode() + b"\n")
    f = s.makefile("rb")
    try:
        for raw in f:
            print(raw.decode().rstrip("\n"), flush=True)
    except KeyboardInterrupt:
        return 0
    finally:
        s.close()
    print("EVENTS_STREAM_ENDED (daemon stopped; run `alo events` again)", flush=True)
    return 1
