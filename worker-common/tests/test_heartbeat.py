"""The heartbeat the workers share."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

import pytest
from yks_worker_common.config import BaseWorkerSettings
from yks_worker_common.heartbeat import beat, heartbeat
from yks_worker_common.runtime import run_until_stopped


def settings(path: Path) -> BaseWorkerSettings:
    return BaseWorkerSettings(
        _env_file=None, heartbeat_file=str(path), heartbeat_interval_seconds=0.01
    )


async def test_beat_touches_the_file_only_when_healthy(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat"
    verdict = False

    async def healthy() -> bool:
        return verdict

    assert await beat(path, healthy) is False
    assert not path.exists()
    verdict = True
    assert await beat(path, healthy) is True
    assert path.exists()


async def test_beat_survives_an_unwritable_file_and_a_failing_check(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def healthy() -> bool:
        return True

    async def broken() -> bool:
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING):
        assert await beat(tmp_path / "missing-dir" / "heartbeat", healthy) is False  # not raised
        assert await beat(tmp_path / "heartbeat", broken) is False
    assert "Could not write the heartbeat file" in caplog.text
    assert "Heartbeat failed" in caplog.text


async def test_heartbeat_keeps_beating_through_failures_and_removes_the_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "heartbeat"
    calls = 0

    async def flaky() -> bool:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("boom")
        return True

    async with heartbeat(settings(path), flaky):
        for _ in range(100):
            if path.exists():
                break
            await asyncio.sleep(0.02)
        assert path.exists()  # beat 3 got through the first two failures
    assert not path.exists()  # a stopped worker isn't healthy


async def test_run_until_stopped_cancels_on_sigterm() -> None:
    started = asyncio.Event()
    cancelled = False

    async def forever() -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise

    stopper = asyncio.create_task(run_until_stopped(forever()))
    await started.wait()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(stopper, 5)  # returns, not raises: the cancel is the normal exit
    assert cancelled
