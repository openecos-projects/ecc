"""Linux process death signalling for child workers."""

import os
import signal


def arm_parent_death_signal(
    parent_pid: int | None = None, *, death_signal: int = signal.SIGKILL
) -> None:
    if parent_pid is None:
        import multiprocessing

        parent = multiprocessing.parent_process()
        if parent is None or parent.pid is None:
            return
        parent_pid = parent.pid

    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, death_signal, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if os.getppid() != parent_pid:
        os.kill(os.getpid(), death_signal)
