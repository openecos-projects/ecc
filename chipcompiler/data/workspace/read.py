"""Read current workspace inputs and paths without modifying the workspace."""

from pathlib import Path

from chipcompiler.utility import json_read

from ..artifacts.spef import is_spef_path
from ..parameter import load_parameter
from ..pdk import get_pdk
from ..pdk.profile_catalog import validate_ics55_cell_paths
from .config import workspace_config_path as workspace_config_toml_path
from .models import Workspace
from .paths import build_workspace_config_paths
from .provenance import read_upstream_provenance


def _origin_input(
    origin: Path,
    patterns: tuple[str, ...],
    configured: str | None,
    *,
    exclude: frozenset[Path] = frozenset(),
) -> Path | None:
    """Prefer the configured basename, then format priority and stable path order."""
    preferred = Path(configured or "").name
    candidates = (
        path
        for pattern in patterns
        for path in sorted(origin.rglob(pattern))
        if path not in exclude and path.is_file()
    )
    return min(candidates, key=lambda p: p.name != preferred, default=None)


def _persisted_golden_verilogs(workspace_dir: Path) -> list[Path]:
    """Declared golden netlists in ledger order, including missing proof inputs."""
    from chipcompiler.data.flow.document import load_flow_document

    goldens: dict[Path, None] = {}
    for step in load_flow_document(workspace_dir / "home" / "flow.json").get("steps", []):
        info = step.get("info") or {}
        if not isinstance(info, dict):
            raise ValueError("flow step info must be an object; create a new workspace")
        golden = info.get("golden_verilog", "")
        if not isinstance(golden, str):
            raise ValueError("flow step info.golden_verilog must be a string")
        if golden:
            goldens[workspace_dir / golden] = None
    return list(goldens)


def _persisted_golden_verilog(workspace_dir: Path) -> Path | None:
    """The first explicit comparison netlist is the workspace default."""
    goldens = _persisted_golden_verilogs(workspace_dir)
    return goldens[0] if goldens else None


def read_workspace(workspace_dir: Path, *, read_only: bool) -> Workspace | None:
    origin_dir = workspace_dir / "origin"
    home_dir = workspace_dir / "home"
    workspace = Workspace(directory=workspace_dir)
    workspace.config = build_workspace_config_paths(workspace)

    config_path = workspace_config_toml_path(workspace_dir)
    if config_path.is_symlink():
        from chipcompiler.data.workspace.config import WorkspaceConfigError

        raise WorkspaceConfigError(f"workspace config is a symlink: {config_path}")
    parameters = load_parameter(config_path)
    if len(parameters.data) <= 0:
        return None

    workspace.parameters = parameters
    pdk = get_pdk(
        pdk_name=parameters.data.get("pdk", ""),
        pdk_root=parameters.data.get("pdk_root", ""),
        pdk_config=parameters.data.get("pdk_config", ""),
        overrides=parameters.data.get("pdk_overrides", {}),
        validate=not read_only,
    )
    inputs = json_read(workspace.config.get("db", "")).get("INPUT", {})
    configured_sdc = inputs.get("sdc_path", "")
    if configured_sdc:
        pdk.sdc = Path(configured_sdc)
        # A copied/derived workspace must use its own frozen timing inputs.
        local_sdc = origin_dir / pdk.sdc.name
        if pdk.sdc.parent.name in {"pre_CTS", "post_CTS"}:
            local_sdc = origin_dir / pdk.sdc.parent.name / pdk.sdc.name
        if local_sdc.is_file():
            pdk.sdc = local_sdc
        elif not pdk.sdc.is_absolute():
            pdk.sdc = workspace_dir / pdk.sdc
    else:
        sdc_path = list(origin_dir.rglob("*.sdc"))
        if sdc_path:
            pdk.sdc = sdc_path[0]

    configured_spef = inputs.get("spef")
    spef_path = sorted(
        (p for p in origin_dir.rglob("*.spef*") if is_spef_path(p) and p.is_file()),
        key=lambda p: (p.name != Path(configured_spef or "").name, p.suffix != ".gz", p),
    )
    if spef_path:
        pdk.spef = spef_path[0]

    if inputs.get("tech_lef_path", "") != "":
        pdk.tech = Path(inputs["tech_lef_path"])
    if inputs.get("lef_paths", []) != []:
        pdk.lefs = [Path(path) for path in inputs["lef_paths"]]
    if inputs.get("lib_path", []) != []:
        pdk.libs = [Path(path) for path in inputs["lib_path"]]
    if pdk.name.lower() == "ics55":
        validate_ics55_cell_paths([*pdk.lefs, *pdk.libs])
    workspace.pdk = pdk

    workspace.design.name = parameters.data.get("design", "")
    workspace.design.top_module = parameters.data.get("top_module", "")
    workspace.design.origin_def = _origin_input(
        origin_dir, ("*.def.gz", "*.def"), inputs.get("def_path")
    )
    # A staging ledger still names the source's origin until publication.
    goldens = []
    for path in _persisted_golden_verilogs(workspace_dir):
        local = origin_dir / path.name
        goldens.append(local if path.parent.name == "origin" and local.is_file() else path)
    if goldens:
        workspace.design.golden_verilog = goldens[0]
    provenance = read_upstream_provenance(workspace_dir)
    entry_inputs = provenance.get("entry_inputs", {}) if isinstance(provenance, dict) else {}
    verilog_entry = entry_inputs.get("verilog", {}) if isinstance(entry_inputs, dict) else {}
    bound = verilog_entry.get("path") if isinstance(verilog_entry, dict) else None
    entry = workspace_dir / bound if isinstance(bound, str) else None
    if (
        isinstance(provenance, dict)
        and provenance.get("mode") == "bounded"
        and entry is not None
        and entry.parent == origin_dir
        and entry.is_file()
    ):
        workspace.design.origin_verilog = entry
    else:
        workspace.design.origin_verilog = _origin_input(
            origin_dir,
            ("*.v.gz", "*.sv", "*.v"),
            inputs.get("verilog_path"),
            exclude=frozenset(goldens),
        )

    persisted_filelist = parameters.data.get("file_list", "")
    if persisted_filelist:
        persisted_filelist = Path(persisted_filelist)
        if not persisted_filelist.is_absolute():
            persisted_filelist = workspace_dir / persisted_filelist
        if persisted_filelist.is_file():
            workspace.design.input_filelist = persisted_filelist

    filelist_path = origin_dir / "filelist"
    if workspace.design.input_filelist is None and filelist_path.exists():
        workspace.design.input_filelist = filelist_path

    workspace.flow.path = home_dir / "flow.json"
    return workspace
