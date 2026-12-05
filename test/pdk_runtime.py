import os
from pathlib import Path


def complete_ics55_pdk_available(pdk_root: str = "") -> bool:
    """Return true when the ICS55 v2 files required by integration tests exist."""
    root = _resolve_ics55_root(pdk_root)
    marker = Path(root) / "VERSION"
    if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != "ics55-v2":
        return False
    stdcell_dir = os.path.join(root, "IP", "STD_cell")
    required = [os.path.join(root, "prtech", "techLEF", "N551P6M_ecos.lef")]
    for vt in ("SVT", "LVT", "HVT"):
        flavor_dir = os.path.join(stdcell_dir, f"ICsprout55_SC9T_BASIC_{vt}")
        required.extend(
            [
                os.path.join(flavor_dir, "lef", f"ICsprout55_9T{vt}_basic.lef"),
                os.path.join(
                    flavor_dir, "liberty", f"ICsprout55_9T{vt}_ss_v1p08_125c_basic_nldm.lib"
                ),
            ]
        )
    return all(os.path.isfile(path) for path in required)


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
