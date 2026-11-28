"""Single-instance watchdog for the probe panel on 127.0.0.1:8768 only.

``tools/run_web_8768.bat`` starts this module. A second copy exits because
``.web/watchdog-8768.lock`` is already held. This process does not take
``.web/watchdog.lock`` and does not start, restart, or stop anything on
8765, 8766, 8767, or 8770.

When ``127.0.0.1:8768`` already accepts a TCP connection or answers
``GET /api/status``, this process does not spawn another
``python -m web --port 8768``. It still starts the panel when that port
is down, and restarts after the child exits while the port is still down.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from web.watchdog import WatchdogLock, panel_is_healthy, tick

HOST = "127.0.0.1"
PORT = 8768
LOCK_NAME = "watchdog-8768.lock"
_ROOT = Path(__file__).resolve().parents[1]


def spawn_argv(python: Optional[str] = None) -> list:
    """The only command this watchdog is allowed to start."""
    return [python or sys.executable, "-m", "web", "--port", "8768"]


def default_spawn(root: Path = _ROOT):
    return subprocess.Popen(spawn_argv(), cwd=str(root))


def run_loop(interval: float = 5.0, root: Optional[Path] = None,
             spawn: Optional[Callable[[], object]] = None,
             sleep: Callable[[float], None] = time.sleep,
             healthy: Optional[Callable[[], bool]] = None) -> int:
    root = Path(root) if root is not None else _ROOT
    lock = WatchdogLock(root / ".web" / LOCK_NAME)
    if not lock.acquire():
        print("8768 watchdog already running; not starting another", flush=True)
        return 0
    if spawn is None:
        spawn = lambda: default_spawn(root)  # noqa: E731
    if healthy is None:
        healthy = lambda: panel_is_healthy(HOST, PORT)  # noqa: E731
    child = None
    try:
        while True:
            child = tick(bool(healthy()), child, spawn)
            sleep(interval)
    except KeyboardInterrupt:
        return 0
    finally:
        lock.release()


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print(
            "web.watch8768 takes no arguments; it only watches 127.0.0.1:8768",
            file=sys.stderr,
        )
        return 2
    return run_loop()


if __name__ == "__main__":
    raise SystemExit(main())
