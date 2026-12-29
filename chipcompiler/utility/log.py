#!/usr/bin/env python

import ctypes
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

# ponytail: process-wide fds require one lock; move tools to subprocesses for parallel capture.
stdio_redirect_lock = threading.RLock()


# TODO: Move some functions to Logger Module
def build_timestamped_log_file(log_file: str, pid: int | None = None) -> str:
    """
    Build a timestamped log file path from a base path.
    Example:
      /tmp/chipcompiler-api-server.log
      -> /tmp/chipcompiler-api-server-20260211-090428-12345.log
    """
    resolved_path = os.path.abspath(os.path.expanduser(log_file))
    base_dir = os.path.dirname(resolved_path) or "."
    base_name = os.path.basename(resolved_path)
    stem, ext = os.path.splitext(base_name)

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    pid_value = os.getpid() if pid is None else pid

    file_name = f"{stem}-{timestamp}-{pid_value}{ext}" if ext else f"{stem}-{timestamp}-{pid_value}"

    return os.path.join(base_dir, file_name)


def rotate_log_on_start(log_file: str, max_bytes: int, backup_count: int) -> None:
    """Rotate log file at startup if it exceeds max_bytes."""
    if max_bytes <= 0 or not os.path.exists(log_file):
        return
    try:
        if os.path.getsize(log_file) < max_bytes:
            return
    except OSError:
        return

    if backup_count <= 0:
        os.remove(log_file)
        return

    # Shift existing backups: .5 -> delete, .4 -> .5, ... .1 -> .2
    oldest = f"{log_file}.{backup_count}"
    if os.path.exists(oldest):
        os.remove(oldest)
    for i in range(backup_count - 1, 0, -1):
        src, dst = f"{log_file}.{i}", f"{log_file}.{i + 1}"
        if os.path.exists(src):
            os.replace(src, dst)
    os.replace(log_file, f"{log_file}.1")


def flush_cstdio() -> None:
    """Flush C stdio buffers (printf/std::cout/glog) that Python-level flushes miss.

    C/C++ output sits in libc's user-space buffer and is written to fd 1/2 only
    on flush, so it must be drained before retargeting the fds, or the pending
    bytes land in whatever the fd points to at flush time.
    """
    with suppress(Exception):
        ctypes.CDLL(None).fflush(None)


def redirect_stdio_to_file(log_file: str) -> TextIO:
    """Redirect process stdout/stderr to log_file at file-descriptor level."""
    # The stream intentionally stays open: its fd is dup2'd onto stdout/stderr below.
    log_stream = open(log_file, "a", encoding="utf-8", buffering=1)  # noqa: SIM115

    for stream in (sys.stdout, sys.stderr):
        with suppress(Exception):
            stream.flush()
    flush_cstdio()

    os.dup2(log_stream.fileno(), 1)
    os.dup2(log_stream.fileno(), 2)
    sys.stdout = os.fdopen(1, "w", encoding="utf-8", buffering=1, closefd=False)
    sys.stderr = os.fdopen(2, "w", encoding="utf-8", buffering=1, closefd=False)
    return log_stream


@contextmanager
def capture_stdio_to_file(log_file: str | Path | None):
    """Redirect fd 1/2 for one scope, then restore the original streams."""
    if not log_file:
        yield
        return

    with stdio_redirect_lock:
        saved_fds = (os.dup(1), os.dup(2))
        saved_streams = (sys.stdout, sys.stderr)
        log_stream = None
        try:
            log_stream = redirect_stdio_to_file(str(log_file))
            yield
        finally:
            for stream in (sys.stdout, sys.stderr):
                with suppress(Exception):
                    stream.flush()
            flush_cstdio()
            os.dup2(saved_fds[0], 1)
            os.dup2(saved_fds[1], 2)
            os.close(saved_fds[0])
            os.close(saved_fds[1])
            sys.stdout, sys.stderr = saved_streams
            if log_stream is not None:
                log_stream.close()


def init_api_runtime_log(
    log_file: str,
    max_bytes: int = 20 * 1024 * 1024,
    backup_count: int = 5,
) -> str:
    """Initialize API runtime logging: rotate if needed, redirect stdio."""
    resolved = os.path.abspath(os.path.expanduser(log_file))
    os.makedirs(os.path.dirname(resolved) or ".", exist_ok=True)
    rotate_log_on_start(resolved, max_bytes, backup_count)
    redirect_stdio_to_file(resolved)
    return resolved


#: Each log file belongs to one workspace, so its lines need not name it.
FILE_FORMAT = "%(asctime)s %(levelname)s %(message)s"
CONSOLE_FORMAT = "%(levelname)s: %(message)s"


def _logger_key(name: str, log_dir: str | Path | None) -> str:
    if not log_dir:
        return name
    directory = Path(log_dir).expanduser().resolve()
    workspace_dir = directory.parent if directory.name == "log" else directory
    return f"{name}:{workspace_dir}"


def close_workspace_logger(name: str, directory: Path) -> None:
    """Release generation-bound files before rename or removal, including on NFS."""
    logger = logging.getLogger(_logger_key(name, directory / "log"))
    # Append-mode handlers reopen on the next write to this workspace path.
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler):
            handler.close()


class Logger:
    def __init__(
        self,
        name: str = "ecc",
        log_file: str | Path | None = None,
        log_dir: str | Path | None = None,
        max_bytes: int = 10 * 1024 * 1024,  # 10MB
        backup_count: int = 5,
        level: int = logging.DEBUG,
        console_level: int | None = None,
        file_level: int | None = None,
        fmt: str = FILE_FORMAT,
    ):
        """A logger writing *fmt* lines to the log file and short lines to stderr.

        The file keeps every level from *level* up, debug notes included; the
        console shows warnings and errors unless *console_level* says otherwise.
        """
        self.logger = logging.getLogger(_logger_key(name, log_dir))
        self.logger.setLevel(level)
        self.logger.propagate = False

        if not self.logger.handlers:
            formatter = logging.Formatter(fmt)

            # A command's stdout carries its records (--plain, --json), so
            # console diagnostics go to stderr.
            console_handler = logging.StreamHandler(sys.stderr)
            console_handler.setFormatter(logging.Formatter(CONSOLE_FORMAT))
            console_handler.setLevel(logging.WARNING if console_level is None else console_level)
            self.logger.addHandler(console_handler)

            if log_file or log_dir:
                file = (
                    log_file
                    if log_file
                    else f"{log_dir}/{name}.{time.strftime('%Y-%m-%d_%H-%M-%S')}"
                )
                file_handler = RotatingFileHandler(
                    file, maxBytes=max_bytes, backupCount=backup_count
                )
                file_handler.setFormatter(formatter)
                file_handler.setLevel(level if file_level is None else file_level)
                self.logger.addHandler(file_handler)

    def debug(self, msg: str, *args, **kwargs):
        self.logger.debug(msg, *args, **kwargs)

    def info(self, msg: str, *args, **kwargs):
        self.logger.info(msg, *args, **kwargs)

    def warning(self, msg: str, *args, **kwargs):
        self.logger.warning(msg, *args, **kwargs)

    def error(self, msg: str, *args, **kwargs):
        self.logger.error(msg, *args, **kwargs)

    def exception(self, msg: str, *args, **kwargs):
        self.logger.exception(msg, *args, **kwargs)

    def critical(self, msg: str, *args, **kwargs):
        self.logger.critical(msg, *args, **kwargs)

    def log_separator(self, max_len=60):
        self.logger.info("#" * max_len)

    def log_section(self, section: str):
        """One line that opens a part of the log."""
        self.logger.info("== %s ==", section)


def create_logger(
    name: str = "ecc",
    log_file: str | Path | None = None,
    log_dir: str | Path | None = None,
    max_bytes: int = 10 * 1024 * 1024,  # 10MB
    backup_count: int = 5,
    level: int = logging.DEBUG,
    console_level: int | None = None,
    file_level: int | None = None,
    fmt: str = FILE_FORMAT,
) -> Logger:
    if log_file is not None and os.path.exists(log_file):
        return Logger(
            name=name,
            log_file=log_file,
            max_bytes=max_bytes,
            backup_count=backup_count,
            level=level,
            console_level=console_level,
            file_level=file_level,
            fmt=fmt,
        )
    elif log_dir is not None and os.path.exists(log_dir):
        return Logger(
            name=name,
            log_dir=log_dir,
            max_bytes=max_bytes,
            backup_count=backup_count,
            level=level,
            console_level=console_level,
            file_level=file_level,
            fmt=fmt,
        )
    else:
        return Logger(
            name=name,
            log_file=None,
            max_bytes=max_bytes,
            backup_count=backup_count,
            level=level,
            console_level=console_level,
            file_level=file_level,
            fmt=fmt,
        )
