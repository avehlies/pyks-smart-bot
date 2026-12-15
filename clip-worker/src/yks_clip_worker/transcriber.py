"""Speech-to-text with faster-whisper (CTranslate2 Whisper; decodes audio/video itself via PyAV).

The model runs in a child process (`ProcessTranscriber`) that exits after a period with no clips,
so its memory goes back to the operating system. Simply deleting the model inside a long-lived
process isn't reliable for that: the allocator tends to keep freed memory for reuse.
"""

from __future__ import annotations

import asyncio
import ctypes
import functools
import importlib
import logging
import multiprocessing
import threading
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

log = logging.getLogger(__name__)


class TranscribeTimeout(Exception):
    """The transcription took longer than allowed; its process was killed."""


class ModelUnavailable(Exception):
    """The model couldn't be loaded (it failed to download or load, ran out of memory, or took
    too long). Every clip would fail the same way, so it's an outage, not the clip's fault."""


class Transcriber(Protocol):
    async def transcribe(self, path: Path) -> str:
        """Return the transcript of an audio/video file ("" if there's no speech)."""
        ...


class SyncTranscriber(Protocol):
    def transcribe(self, path: Path) -> str: ...


def has_audio(path: Path) -> bool:
    """Does the file have at least one audio stream?"""
    import av  # comes with faster-whisper; only needed in the child process

    with av.open(str(path)) as container:
        return len(container.streams.audio) > 0


@functools.cache
def _malloc_trim() -> Callable[[int], int] | None:
    try:
        return ctypes.CDLL("libc.so.6").malloc_trim  # type: ignore[no-any-return]
    except (OSError, AttributeError):  # not glibc (macOS, musl): nothing to call
        return None


def release_free_memory() -> None:
    """Hand the heap's free memory back to the operating system (glibc only; no-op elsewhere).

    glibc keeps freed memory for reuse instead of returning it. Loading a model leaves a lot of it
    behind (faster-whisper's models are stored as float16 and converted to int8 on load: about
    0.7 GB for medium.en), and so does each transcription, so the child calls this after both.
    """
    if (trim := _malloc_trim()) is not None:
        trim(0)


class WhisperTranscriber:
    """Blocking faster-whisper wrapper. Loads the model on first use (the first run downloads it
    into the Hugging Face cache). Used inside the child process.

    `model_path`, if set, is a local model directory to load instead (e.g. one pre-converted to
    int8); `model` still names it. `language` is the clips' language code ("en"); empty means
    English for `.en` models and detecting it per clip otherwise.
    """

    def __init__(
        self,
        model: str,
        *,
        model_path: str = "",
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 5,
        cpu_threads: int = 0,
        language: str = "",
    ) -> None:
        self._name = model
        self._language = language or ("en" if model.endswith(".en") else None)
        self._path = model_path
        self._device = device
        self._compute_type = compute_type
        self._beam_size = beam_size
        self._cpu_threads = cpu_threads  # 0: faster-whisper's default (4)
        self._model: WhisperModel | None = None
        self._lock = threading.Lock()

    def load(self) -> None:
        """Load the model now (a no-op if it's loaded), so a failure shows up before any clip."""
        self._load()

    def _load(self) -> WhisperModel:
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel  # heavy import; only when needed

                started = time.monotonic()
                self._model = WhisperModel(
                    self._path or self._name,
                    device=self._device,
                    compute_type=self._compute_type,
                    cpu_threads=self._cpu_threads,
                )
                release_free_memory()
                log.info(
                    "Loaded Whisper model %s%s (%s, %s, %s CPU threads) in %.1fs",
                    self._name,
                    f" from {self._path}" if self._path else "",
                    self._device,
                    self._compute_type,
                    self._cpu_threads or "default",
                    time.monotonic() - started,
                )
            return self._model

    def transcribe(self, path: Path) -> str:
        if not has_audio(path):
            # faster-whisper raises IndexError on files with no audio track (e.g. silent videos).
            log.info("%s has no audio track; nothing to transcribe.", path.name)
            return ""
        model = self._load()
        try:
            segments, _info = model.transcribe(
                str(path),
                beam_size=self._beam_size,
                language=self._language,
                vad_filter=True,  # skip silence and music beds
            )
            # `segments` is lazy: iterating it is what actually runs the model.
            return " ".join(segment.text.strip() for segment in segments).strip()
        finally:
            release_free_memory()


# --- the child process ------------------------------------------------------------------------


@dataclass(frozen=True)
class BackendSpec:
    """How the child process builds its transcriber: "module:callable" plus keyword arguments.
    (A string, so it pickles cleanly into a freshly spawned process.)"""

    factory: str = "yks_clip_worker.transcriber:WhisperTranscriber"
    kwargs: tuple[tuple[str, Any], ...] = ()


_CHILD_BACKEND: SyncTranscriber | None = None


def _child_init(spec: BackendSpec, log_level: int) -> None:
    global _CHILD_BACKEND
    logging.basicConfig(
        level=log_level, format="%(asctime)s %(levelname)-8s %(name)s[child]: %(message)s"
    )
    module_name, _, attr = spec.factory.partition(":")
    factory: Callable[..., SyncTranscriber] = getattr(importlib.import_module(module_name), attr)
    _CHILD_BACKEND = factory(**dict(spec.kwargs))


def _child_load() -> None:
    """Load the model, if the backend has a separate step for it."""
    assert _CHILD_BACKEND is not None, "child process was not initialised"
    load = getattr(_CHILD_BACKEND, "load", None)
    if load is not None:
        load()


def _child_transcribe(path: str) -> str:
    assert _CHILD_BACKEND is not None, "child process was not initialised"
    return _CHILD_BACKEND.transcribe(Path(path))


class ProcessTranscriber:
    """Runs the transcriber in one child process, started on demand and stopped when idle.

    * The first clip starts the child (a few seconds: process start + model load).
    * After `idle_seconds` with no clips, the child exits and all of its memory is freed.
      `idle_seconds <= 0` keeps it running for good.
    * The model is loaded right after the child starts, as a step of its own. If that fails
      (or the child dies, or it takes over `timeout_seconds`), ModelUnavailable is raised.
    * If the child crashes while transcribing, the clip fails (and is retried later); the next
      clip starts a new child. A child that died while idle is replaced without failing a clip.
    * A clip that takes longer than `timeout_seconds` (a hung decoder, say) has its child killed
      and raises TranscribeTimeout. `timeout_seconds <= 0` waits forever.
    """

    def __init__(
        self, spec: BackendSpec, *, idle_seconds: float = 300.0, timeout_seconds: float = 0.0
    ) -> None:
        self._spec = spec
        self._idle_seconds = idle_seconds
        self._timeout = timeout_seconds if timeout_seconds > 0 else None
        self._pool: ProcessPoolExecutor | None = None
        self._idle_timer: asyncio.TimerHandle | None = None
        self._busy = 0

    @classmethod
    def whisper(
        cls,
        model: str,
        *,
        model_path: str = "",
        device: str,
        compute_type: str,
        beam_size: int,
        idle_seconds: float,
        timeout_seconds: float = 0.0,
        cpu_threads: int = 0,
        language: str = "",
    ) -> ProcessTranscriber:
        kwargs = {
            "model": model,
            "model_path": model_path,
            "device": device,
            "compute_type": compute_type,
            "beam_size": beam_size,
            "cpu_threads": cpu_threads,
            "language": language,
        }
        return cls(
            BackendSpec(kwargs=tuple(kwargs.items())),
            idle_seconds=idle_seconds,
            timeout_seconds=timeout_seconds,
        )

    @property
    def loaded(self) -> bool:
        """Is the child process (and therefore the model) currently running?"""
        return self._pool is not None

    def _start(self) -> ProcessPoolExecutor:
        log.info("Starting the transcription process.")
        return ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),  # a clean process, no forked state
            initializer=_child_init,
            initargs=(self._spec, logging.getLogger().getEffectiveLevel()),
        )

    async def _start_loaded(self) -> ProcessPoolExecutor:
        """Start a child and load the model in it, as a step of its own: a model that can't load
        raises ModelUnavailable (and the child is discarded), not a failure of the clip."""
        pool = self._pool = self._start()
        try:
            future = asyncio.get_running_loop().run_in_executor(pool, _child_load)
            await asyncio.wait_for(future, self._timeout)
        except asyncio.CancelledError:
            self._discard(pool)
            raise
        except Exception as exc:  # includes a timeout, and the child dying (out of memory)
            if self._pool is pool:
                self._pool = None
            await self._kill(pool)
            if isinstance(exc, BrokenProcessPool):
                reason = "the transcription process died while loading it (out of memory?)"
            elif isinstance(exc, TimeoutError):
                reason = f"loading took over {self._timeout:.0f}s"
            else:
                reason = f"{type(exc).__name__}: {exc}"
            raise ModelUnavailable(f"Couldn't load the Whisper model: {reason}") from exc
        return pool

    def _discard(self, pool: ProcessPoolExecutor) -> None:
        """Drop a child without waiting for it."""
        if self._pool is pool:
            self._pool = None
        for process in list(getattr(pool, "_processes", {}).values()):
            process.terminate()
        pool.shutdown(wait=False, cancel_futures=True)

    async def transcribe(self, path: Path) -> str:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        self._busy += 1
        pool = self._pool
        try:
            if pool is None:
                pool = await self._start_loaded()
            try:
                future = asyncio.get_running_loop().run_in_executor(
                    pool, _child_transcribe, str(path)
                )
            except BrokenProcessPool:  # the idle child died: not this clip's doing
                log.warning("The idle transcription process had died; starting a new one.")
                self._discard(pool)
                pool = await self._start_loaded()
                future = asyncio.get_running_loop().run_in_executor(
                    pool, _child_transcribe, str(path)
                )
            return await asyncio.wait_for(future, self._timeout)
        except TimeoutError:
            log.error(
                "Transcribing %s took over %ds; killing the transcription process.",
                path.name,
                self._timeout,
            )
            if self._pool is pool:
                self._pool = None
            await self._kill(pool)
            raise TranscribeTimeout(f"Transcription took over {self._timeout:.0f}s") from None
        except BrokenProcessPool:
            log.error("The transcription process died; it will be restarted for the next clip.")
            self._stop()
            raise
        finally:
            self._busy -= 1
            self._schedule_unload()

    def _schedule_unload(self) -> None:
        if self._busy or self._pool is None or self._idle_seconds <= 0:
            return
        loop = asyncio.get_running_loop()
        self._idle_timer = loop.call_later(self._idle_seconds, self._unload_if_idle)

    def _unload_if_idle(self) -> None:
        self._idle_timer = None
        if self._busy == 0 and self._pool is not None:
            log.info(
                "No clips for %ds; stopping the transcription process to free its memory.",
                self._idle_seconds,
            )
            self._stop()

    def _stop(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    async def aclose(self) -> None:
        """Stop the child now (shutdown). A clip in progress is abandoned (and handed back)."""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        pool, self._pool = self._pool, None
        if pool is not None:
            await self._kill(pool)

    @staticmethod
    async def _kill(pool: ProcessPoolExecutor) -> None:
        """Stop the child without waiting for its current transcription to finish."""
        for process in list(getattr(pool, "_processes", {}).values()):
            process.terminate()
        await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)
