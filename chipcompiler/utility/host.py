"""Process identity on the local Linux host."""

import hashlib
import re
from pathlib import Path

SAFE_PROCESS_TOKEN = re.compile(r"[A-Za-z0-9._:@+-]{1,128}\Z")


class RuntimeProcessError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def boot_id() -> str:
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeProcessError("host_identity_unavailable", str(exc)) from exc
    if not SAFE_PROCESS_TOKEN.fullmatch(value):
        raise RuntimeProcessError("host_identity_unavailable", "invalid Linux boot ID")
    return value


def host_id() -> str:
    sources = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
    for path in sources:
        try:
            value = path.read_bytes().strip()
        except OSError:
            continue
        if value:
            return hashlib.sha256(value).hexdigest()
    try:
        namespace = Path("/proc/self/ns/pid").stat()
        identity = f"linux-boot:{boot_id()}:pidns:{namespace.st_dev}:{namespace.st_ino}"
    except OSError as exc:
        raise RuntimeProcessError("host_identity_unavailable", str(exc)) from exc
    return hashlib.sha256(identity.encode("ascii")).hexdigest()
