"""`yks-short-worker-health`: the Docker healthcheck. Exits 0 if the worker's heartbeat is recent.

See `yks_worker_common.heartbeat` and the worker's `Worker.healthy`.
"""

from __future__ import annotations

from yks_worker_common import health

from yks_short_worker.config import get_settings


def main() -> None:
    health.main(get_settings())


if __name__ == "__main__":
    main()
