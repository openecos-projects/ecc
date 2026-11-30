import os
from pathlib import Path


def complete_ics55_pdk_available(pdk_root: str = "") -> bool:
    """Return true when the real ICS55 PDK files required by integration tests exist."""
    from chipcompiler.data import get_pdk

    try:
        pdk = get_pdk("ics55", pdk_root=_resolve_ics55_root(pdk_root))
    except (ValueError, FileNotFoundError):
        return False
    return pdk.tech is not None and len(pdk.lefs) == len(pdk.libs) == 3


def _resolve_ics55_root(pdk_root: str = "") -> str:
    explicit = (pdk_root or "").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))

    env_root = os.environ.get("ECC_PDK_ROOT", "").strip()
    if env_root:
        return os.path.abspath(os.path.expanduser(env_root))

    current_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(current_dir)
    return os.path.join(os.path.dirname(repo_root), "pdk", "icsprout55-pdk")
