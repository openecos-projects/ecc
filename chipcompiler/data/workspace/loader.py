"""Hydrate a Workspace from committed current-format files."""

from pathlib import Path
from typing import Any

from chipcompiler.utility import Logger, create_logger, json_read

from ..parameter import load_parameter
from ..pdk import get_pdk
from ..schema_versions import PARAMS_TOML, require_file_schema_version
from .config import (
    workspace_config_path as workspace_config_toml_path,
)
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


def load_workspace(directory: str | Path, *, read_only: bool = False) -> Any:
    from . import (
        Workspace,
        _persisted_golden_verilogs,
        build_workspace_config_paths,
        log_parameters,
        log_workspace,
    )

    workspace_dir = Path(directory).expanduser().resolve()
    origin_dir = workspace_dir / "origin"
    home_dir = workspace_dir / "home"
    if not workspace_dir.exists():
        return None

    if not read_only:
        from .transaction import recover_workspace_file_transaction

        recover_workspace_file_transaction(workspace_dir)
        require_file_schema_version(PARAMS_TOML, workspace_dir)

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
    from chipcompiler.tools.ecc.spef_io import is_spef_path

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
    from ..flow.options import sync_flow_options_projection

    sync_flow_options_projection(workspace, persist=not read_only)
    if read_only:
        workspace.logger = Logger(name=parameters.data["design"])
    else:
        home_dir.mkdir(parents=True, exist_ok=True)
        workspace.config["dir"].mkdir(parents=True, exist_ok=True)
        workspace.logger = create_logger(
            name=parameters.data["design"], log_dir=workspace_dir / "log"
        )
        log_workspace(workspace)
        log_parameters(workspace)

    return workspace
