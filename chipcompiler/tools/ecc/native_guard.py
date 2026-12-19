"""Install the native crash handler once per binding in each worker process."""

import os
import stat
from threading import Lock

# Keep the binding alive so its identity cannot be recycled in a long-lived process.
_installed: dict[tuple[int, int], tuple[object, int | None]] = {}
_lock = Lock()


def crash_pipe_fd() -> int | None:
    raw = os.environ.get("ECOS_CRASH_PIPE_FD")
    if raw is None:
        return None
    import fcntl

    try:
        if not raw.strip().isascii() or not raw.strip().isdecimal():
            raise ValueError
        fd = int(raw)
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        if not stat.S_ISFIFO(os.fstat(fd).st_mode) or flags & os.O_ACCMODE == os.O_RDONLY:
            raise ValueError("expected a writable pipe")
    except (ValueError, OverflowError, OSError) as exc:
        raise RuntimeError(f"Invalid ECOS_CRASH_PIPE_FD: {raw!r}") from exc
    return fd


def install_native_crash_guard(ecc_module: object | None, *, tool_id: str = "") -> None:
    if ecc_module is None:
        if tool_id == "ecc" and "ECOS_CRASH_PIPE_FD" in os.environ:
            raise RuntimeError("Supervisor set ECOS_CRASH_PIPE_FD but ecc_module is None")
        return
    getter = getattr(ecc_module, "get_ecc", None)
    binding = getter() if callable(getter) else getattr(ecc_module, "ecc", ecc_module)
    if binding is None:
        raise RuntimeError("ECC native binding is missing")
    fd = crash_pipe_fd()
    name = "install_crash_handler_fd" if fd is not None else "install_crash_handler"
    installer = getattr(binding, name, None)
    if not callable(installer):
        raise RuntimeError(f"ecc_module does not expose {name}")
    key = (os.getpid(), id(binding))
    with _lock:
        if key in _installed:
            if _installed[key][1] != fd:
                raise RuntimeError("ECOS_CRASH_PIPE_FD changed after crash handler installation")
            return
        disable_core = True
        if not installer(fd if fd is not None else "", disable_core):
            raise RuntimeError(f"ecc-tools {name} returned False")
        _installed[key] = (binding, fd)
