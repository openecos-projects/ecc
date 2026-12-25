"""Shared logger and subflow doubles for ECC runner tests."""

from typing import Any


def _fake_logger() -> Any:
    return FakeLogger()


def _fake_subflow() -> Any:
    return FakeSubFlow()


class FakeLogger:
    def __init__(self):
        self.infos = []
        self.warnings = []
        self.errors = []

    def info(self, message, *args):
        self.infos.append((message, args))

    def warning(self, message, *args):
        self.warnings.append((message, args))

    def error(self, message, *args):
        self.errors.append((message, args))


class FakeSubFlow:
    def __init__(self, *args, **kwargs):
        self.updates = []

    def update_step(self, **kwargs):
        self.updates.append(kwargs)
