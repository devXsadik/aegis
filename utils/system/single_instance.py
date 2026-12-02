"""One pipeline per checkout.

Every `./run.sh` used to add a pipeline: `make stop` only freed the API / dashboard ports, and the
run.sh supervisor restarted its pipeline. Three `main.py --multi` then shared one webcam and wrote
snapshots into one SQLite file at once (the dev DB was found corrupted with three running).

An exclusive flock on `.run/pipeline.lock`: the OS drops it when the process ends, however it ends,
so a crash never leaves a stale lock. The file also holds the PID for `make stop`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

ALREADY_RUNNING_EXIT = 3          # run.sh's supervisor does not restart on this code

_held = None                      # keeps the locked file object alive for the process lifetime


def lock_path(root: Path) -> Path:
    return Path(root) / ".run" / "pipeline.lock"


def holder_pid(path: Path) -> Optional[int]:
    try:
        return int(path.read_text().strip() or 0) or None
    except (OSError, ValueError):
        return None


def acquire(root: Path) -> Optional[int]:
    """Take the lock. None when taken; the PID of the pipeline holding it otherwise.
    Platforms without fcntl (Windows) always get the lock: no guard there."""
    global _held
    try:
        import fcntl
    except ImportError:
        return None
    path = lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return holder_pid(path) or -1
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    _held = f
    return None
