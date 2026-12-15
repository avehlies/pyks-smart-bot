"""The shared healthcheck and DSN parsing (no database needed)."""

from __future__ import annotations

from pathlib import Path

import pytest
from yks_worker_common.config import BaseWorkerSettings, asyncpg_dsn
from yks_worker_common.health import check, effective_max_age, main


def test_health_check(tmp_path: Path) -> None:
    heartbeat = tmp_path / "heartbeat"
    assert "no heartbeat file" in check(heartbeat, 120)
    heartbeat.touch()
    modified = heartbeat.stat().st_mtime
    assert check(heartbeat, 120, now=modified + 60) is None
    assert "last heartbeat 180s ago" in check(heartbeat, 120, now=modified + 180)


def test_health_limit_is_at_least_two_beats() -> None:
    assert effective_max_age(120, 30) == 120
    assert effective_max_age(120, 60) == 130  # the short worker's interval, same .env
    assert effective_max_age(300, 60) == 300


def test_main_exits_1_without_a_heartbeat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = BaseWorkerSettings(_env_file=None, heartbeat_file=str(tmp_path / "heartbeat"))
    with pytest.raises(SystemExit) as stopped:
        main(settings)
    assert stopped.value.code == 1
    assert "no heartbeat file" in capsys.readouterr().err
    (tmp_path / "heartbeat").touch()
    main(settings)
    assert capsys.readouterr().out == "ok\n"


def test_dsn_accepts_the_bots_url() -> None:
    assert asyncpg_dsn("postgresql+asyncpg://u:p@db/yks") == "postgresql://u:p@db/yks"
    assert asyncpg_dsn("postgres://u:p@db/yks") == "postgresql://u:p@db/yks"
    assert BaseWorkerSettings(_env_file=None, database_url="postgres://u@db/x").database_url == (
        "postgresql://u@db/x"
    )
