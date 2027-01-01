"""Observe step log appends during Replay capture without redirecting or slowing tool stdout.

Times describe when flushed bytes were observed, not when the tool emitted them.
The initial offset excludes previous runs because ECC normally appends step logs.
"""

import gzip
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

from chipcompiler.replay.storage import atomic_json, within
from chipcompiler.utility.file import default_file_mode

logger = logging.getLogger(__name__)
MAX_BYTES = 64 * 1024 * 1024
POLL_SECONDS = 0.1


@contextmanager
def rewriting_log(path):
    """Synchronize an intentional truncate with this worker's log reader."""
    capture = active_log.get()
    if capture is None:
        yield
        return
    source = capture.workspace_dir / path
    if (source.parent.resolve() / source.name) != capture.source:
        yield
        return
    with capture.lock:
        yield
        capture.offset = 0
        capture.identity = None


def open_step_log(path: str | Path, *, encoding: str | None = None):
    with rewriting_log(path):
        return open(path, "w", encoding=encoding)


class LogCapture:
    def __init__(
        self, source: Path, directory: Path, started_ns: int, *, workspace_dir: Path | None = None
    ):
        self.lock = threading.Lock()
        self.source = source
        self.directory = directory
        self.started_ns = started_ns
        self.workspace_dir = workspace_dir if workspace_dir is not None else source.parent
        try:
            stat = source.stat()
        except FileNotFoundError:
            self.offset = 0
            self.identity = None
        else:
            self.offset = stat.st_size
            self.identity = (stat.st_dev, stat.st_ino)
        self.count = 0
        self.observations = []
        self.truncated = False
        self.error = ""
        self.stop = threading.Event()
        self.abandoned = threading.Event()
        # An abandoned spool must never appear in the inventory of frozen logs.
        self.target = directory / "step.log"
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.thread = threading.Thread(target=self._run, name="replay-log", daemon=True)
        self.stream = self.target.open("wb")

    @classmethod
    def start(cls, workspace, step, directory: Path, started_ns: int):
        path = getattr(getattr(step, "log", None), "file", None)
        if not path:
            return None
        try:
            source = Path(path)
            if not source.is_absolute():
                source = Path(workspace.directory) / source
            # Validate even when the log has not been created yet.
            source = within(Path(workspace.directory), source.parent) / source.name
            if source.is_symlink():
                within(Path(workspace.directory), source)
            capture = cls(source, directory, started_ns, workspace_dir=Path(workspace.directory))
            try:
                capture.thread.start()
            except Exception:
                try:
                    capture.stream.close()
                finally:
                    capture.target.unlink(missing_ok=True)
                raise
            return capture
        except Exception as error:
            logger.warning("Replay log capture unavailable: %s", error)
            return None

    def poll(self):
        if self.truncated:
            return
        try:
            stat = self.source.stat()
        except FileNotFoundError:
            return
        identity = (stat.st_dev, stat.st_ino)
        if self.identity is not None and (self.identity != identity or stat.st_size < self.offset):
            raise ValueError("Step log was replaced or truncated during capture")
        self.identity = identity
        # Bound each read and preserve the real output byte order, including UTF-8.
        end = stat.st_size
        with self.source.open("rb") as source:
            source.seek(self.offset)
            while self.offset < end and self.count < MAX_BYTES:
                data = source.read(min(1024 * 1024, end - self.offset, MAX_BYTES - self.count))
                if not data:
                    break
                self.stream.write(data)
                self.offset += len(data)
                self.count += len(data)
        self.truncated = self.offset < end and self.count >= MAX_BYTES
        if self.observations and self.observations[-1]["end_byte"] == self.count:
            return
        if self.count:
            self.observations.append(
                {
                    "elapsed_ns": max(0, time.monotonic_ns() - self.started_ns),
                    "end_byte": self.count,
                }
            )

    def _run(self):
        try:
            while not self.stop.wait(POLL_SECONDS):
                with self.lock:
                    self.poll()
            with self.lock:
                self.poll()
        except Exception as error:
            self.error = str(error)
        finally:
            try:
                self.stream.close()
            except OSError as error:
                self.error = self.error or str(error)
            if self.abandoned.is_set():
                with suppress(OSError):
                    self.target.unlink(missing_ok=True)

    def finish(self) -> dict:
        from chipcompiler.utility.log import flush_cstdio

        try:
            for stream in (sys.stdout, sys.stderr):
                with suppress(OSError, ValueError):
                    stream.flush()
            flush_cstdio()
        finally:
            self.stop.set()
            try:
                self.thread.join(timeout=5.0)
            finally:
                if self.thread.is_alive():
                    # The reader owns the descriptor until its pending IO returns.
                    self.abandoned.set()
                else:
                    self.stream.close()
        if self.abandoned.is_set():
            self.error = "Replay log reader did not stop within 5 seconds"
            logger.warning("%s", self.error)
            return {"log_unavailable": self.error}
        if self.error:
            logger.warning("Replay log capture unavailable: %s", self.error)
            self.target.unlink(missing_ok=True)
            return {"log_unavailable": self.error}
        compressed = self.directory / "logs/step.log.gz"
        compressed.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=compressed.parent, delete=False) as tmp:
            temporary = Path(tmp.name)
            try:
                with (
                    self.target.open("rb") as source,
                    gzip.GzipFile(
                        filename="", fileobj=tmp, mode="wb", compresslevel=1, mtime=0
                    ) as archive,
                ):
                    shutil.copyfileobj(source, archive, length=1024 * 1024)
                tmp.flush()
                os.fchmod(tmp.fileno(), default_file_mode())
                temporary.replace(compressed)
            finally:
                temporary.unlink(missing_ok=True)
                self.target.unlink(missing_ok=True)
        index = {
            "schema": "ecos.replay.log.v1",
            "path": "logs/step.log.gz",
            "encoding": "gzip",
            "time_basis": "observed_monotonic",
            "poll_interval_ns": int(POLL_SECONDS * 1_000_000_000),
            "truncated": self.truncated,
            "observations": self.observations,
        }
        atomic_json(self.directory / "logs/index.json", index)
        return {"log_index": "logs/index.json"}


active_log: ContextVar[LogCapture | None] = ContextVar("active_replay_log", default=None)
