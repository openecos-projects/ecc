"""Keep the solver's process-wide signal changes local to formal tests."""

import signal

import pytest


@pytest.fixture(scope="package", autouse=True)
def _restore_sigint_after_solver():
    # Z3 can leave SIGINT restarting blocking waits. Reinstall the original
    # handler so Ctrl-C interrupts Python worker waits in subsequent tests.
    handler = signal.getsignal(signal.SIGINT)
    yield
    if handler is not None:
        signal.signal(signal.SIGINT, handler)
