# YKS worker common

Code shared by the two worker apps ([clip-worker](../clip-worker/README.md) and [short-worker](../short-worker/README.md)), so the two don't each keep a copy. It is a library, not an application, and imports no bot code.

- `config.py`: `BaseWorkerSettings` (database URL, log level, heartbeat settings) and `asyncpg_dsn`.
- `heartbeat.py`: touches the heartbeat file while the worker says it is healthy; removes it on exit.
- `health.py`: the Docker healthcheck (`yks-clip-worker-health`, `yks-short-worker-health`) that reads it.
- `runtime.py`: logging setup, and running a coroutine until SIGTERM or SIGINT.

Its tests are in `tests/`; run them with the rest from the repository root.
