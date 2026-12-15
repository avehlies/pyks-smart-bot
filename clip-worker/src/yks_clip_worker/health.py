"""`yks-clip-worker-health`: the Docker healthcheck. Exits 0 if the worker's heartbeat is recent.

The running worker touches HEARTBEAT_FILE every HEARTBEAT_INTERVAL_SECONDS, but only while the
database answers and the queue isn't stuck (see `Worker.beat`).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from yks_clip_worker.config import get_settings


def check(path: Path, max_age: float, *, now: float | None = None) -> str | None:
    """None if the heartbeat is fresh, otherwise why not."""
    try:
        modified = path.stat().st_mtime
    except FileNotFoundError:
        return f"no heartbeat file at {path}"
    age = (time.time() if now is None else now) - modified
    if age > max_age:
        return f"last heartbeat {age:.0f}s ago (limit {max_age:.0f}s)"
    return None


def effective_max_age(max_age: float, interval: float) -> float:
    """Never less than two beats plus a margin. Both workers read the same HEARTBEAT_* names from
    one .env but beat at different intervals, so a limit that suits one would flap the other."""
    return max(max_age, 2 * interval + 10)


def main() -> None:
    settings = get_settings()
    max_age = effective_max_age(
        settings.heartbeat_max_age_seconds, settings.heartbeat_interval_seconds
    )
    problem = check(Path(settings.heartbeat_file), max_age)
    if problem:
        print(f"unhealthy: {problem}", file=sys.stderr)
        sys.exit(1)
    print("ok")


if __name__ == "__main__":
    main()
