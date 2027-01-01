"""Persist external design inputs into a new workspace.

Copies the declared origin inputs (DEF, RTL or netlist, optional golden
netlist, filelist with referenced sources, SDC, and SPEF) into
``origin/`` and rebases the workspace's design fields onto the copied
files. Extracted from create_workspace so the workspace package root
stays focused on the workspace model.
"""

import os
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path

from chipcompiler.utility.file import (
    ensure_path_user_rw,
    ensure_user_rw_mode,
    publish_staged_files,
)
from chipcompiler.utility.filelist import (
    MaterializedFilelist,
    parse_filelist_content,
    parse_incdir_content,
    resolve_real_path,
)
from chipcompiler.utility.path import path_is_within

from .filelist_copy import (
    FrozenFilelistPlan,
    log_filelist_freeze_summary,
    prepare_filelist_freeze,
    source_identity,
    stage_filelist_freeze,
)
from .models import Workspace
from .origin_validation import (
    destination_slot,
    validate_file_destination,
    validate_origin_dir,
)
from .sdc import is_generated_sdc
from .sdc_inputs import SdcInputs, frequency_is_explicit, validate_primary_frequency


def origin_timing_parameters(workspace) -> dict:
    """Read and validate the external clock snapshot before creating workspace files."""
    source = workspace.pdk.sdc
    if not source or not source.exists() or is_generated_sdc(source):
        return {}
    snapshot = SdcInputs.from_file(source).parameters()
    parameters = workspace.parameters.data
    if frequency_is_explicit(parameters):
        validate_primary_frequency(snapshot["frequency_max"], parameters.get("frequency_max"))
    return snapshot


def persist_origin_inputs(
    workspace,
    origin_dir: Path,
    workspace_dir: Path,
    *,
    origin_def,
    origin_verilog,
    input_filelist,
    golden_verilog,
    timing_parameters: dict | None = None,
    filelist_plan: "MaterializedFilelist | None" = None,
) -> None:
    """Stage and atomically publish every declared input into origin/, then rebind workspace."""
    val_ctx = validate_origin_dir(origin_dir, workspace_dir)

    # Plan the filelist freeze first so every role checks collisions against one
    # unified destination map before anything is staged or published into origin/.
    input_filelist_path = Path(input_filelist) if input_filelist else None
    frozen_filelist_plan: FrozenFilelistPlan | None = None
    filelist_target: Path | None = None
    if input_filelist_path and input_filelist_path.exists():
        frozen_filelist_plan = prepare_filelist_freeze(
            input_filelist=str(input_filelist_path),
            workspace_dir=str(workspace_dir),
            logger=workspace.logger,
            origin_dir=origin_dir,
            validation_ctx=val_ctx,
            filelist_plan=filelist_plan,
        )
        filelist_target = frozen_filelist_plan.new_filelist

    claimed_resolved: dict[Path, tuple[int, int] | None] = (
        dict(frozen_filelist_plan.resolved_file_sources) if frozen_filelist_plan is not None else {}
    )
    claimed_slots: dict[Path, tuple[int, int] | None] = (
        dict(frozen_filelist_plan.slot_file_sources) if frozen_filelist_plan is not None else {}
    )
    claimed_dirs: set[Path] = (
        set(frozen_filelist_plan.resolved_required_dirs)
        if frozen_filelist_plan is not None
        else set()
    )
    golden_slot: Path | None = None
    extra_copies: list[tuple[Path, Path, tuple[int, int]]] = []

    def _claim_input(
        src_path: Path,
        dst_path: Path,
        role: str,
        *,
        src_id: tuple[int, int] | None = None,
    ) -> tuple[bool, tuple[int, int]]:
        resolved_dst = validate_file_destination(str(dst_path), val_ctx, str(src_path))
        slot = destination_slot(dst_path)
        if resolved_dst in claimed_dirs or slot in claimed_dirs:
            raise ValueError(f"{role} destination collides with a required directory: {dst_path}")
        resolved_src_id = source_identity(src_path) if src_id is None else src_id
        for table, key in ((claimed_resolved, resolved_dst), (claimed_slots, slot)):
            if key in table:
                existing = table[key]
                if existing is None or key == golden_slot or existing != resolved_src_id:
                    raise ValueError(f"{role} destination collides with another input: {dst_path}")
        # Only deduplicate when the exact publish slot (resolved parent + leaf name) is
        # already claimed by the same source; a pre-existing leaf symlink like
        # origin/alias.v -> origin/top.v is replaced in place by os.replace, so dropping
        # origin/top.v would leave origin/top.v with stale bytes.
        if slot in claimed_slots:
            return False, resolved_src_id
        claimed_resolved[resolved_dst] = resolved_src_id
        claimed_slots[slot] = resolved_src_id
        return True, resolved_src_id

    origin_def_path = Path(origin_def) if origin_def else None
    if origin_def_path and origin_def_path.exists():
        def_target: Path | None = origin_dir / origin_def_path.name
        needs_copy, src_id = _claim_input(origin_def_path, def_target, "origin DEF")
        if needs_copy:
            extra_copies.append((origin_def_path, def_target, src_id))
    else:
        def_target = origin_dir / f"{workspace.design.name}.def" if origin_def else None

    origin_verilog_path = Path(origin_verilog) if origin_verilog else None
    if origin_verilog_path and origin_verilog_path.exists():
        verilog_target = origin_dir / origin_verilog_path.name
        needs_copy, src_id = _claim_input(origin_verilog_path, verilog_target, "origin Verilog")
        if needs_copy:
            extra_copies.append((origin_verilog_path, verilog_target, src_id))
    else:
        verilog_target = origin_dir / f"{workspace.design.name}.v"

    golden_verilog_path = Path(golden_verilog) if golden_verilog else None
    golden_target: Path | None = None
    if golden_verilog_path and golden_verilog_path.exists():
        golden_target = origin_dir / f"golden_{golden_verilog_path.name}"
        golden_candidate_resolved = golden_target.resolve()
        golden_candidate_slot = destination_slot(golden_target)
        if (
            golden_target == verilog_target
            or golden_target.exists()
            or golden_candidate_resolved in claimed_resolved
            or golden_candidate_slot in claimed_slots
            or golden_candidate_resolved in claimed_dirs
            or golden_candidate_slot in claimed_dirs
        ):
            # The generated golden name collides with the primary netlist
            # (or another input): copying would silently overwrite a real
            # input and could make LEC compare a file with itself.
            raise ValueError(
                f"golden netlist name collides with an existing input: {golden_target}"
            )
        needs_copy, src_id = _claim_input(golden_verilog_path, golden_target, "golden netlist")
        if needs_copy:
            golden_slot = golden_candidate_slot
            extra_copies.append((golden_verilog_path, golden_target, src_id))

    spef_target: Path | None = None
    if workspace.pdk.spef and workspace.pdk.spef.exists():
        spef_src = Path(workspace.pdk.spef)
        if spef_src.name.endswith(".spef.gz"):
            from chipcompiler.utility.compressed_io import verify_gzip_file

            verify_gzip_file(spef_src)
        spef_dest = origin_dir / spef_src.name
        spef_target = spef_dest
        needs_copy, src_id = _claim_input(spef_src, spef_dest, "SPEF")
        if needs_copy:
            extra_copies.append((spef_src, spef_dest, src_id))

    sdc_src = Path(workspace.pdk.sdc) if workspace.pdk.sdc and workspace.pdk.sdc.exists() else None
    sdc_inputs: SdcInputs | None = None

    if frozen_filelist_plan is not None or extra_copies or sdc_src is not None:
        with tempfile.TemporaryDirectory(prefix="ecc-origin-stage-") as stage_dir:
            stage_root = Path(stage_dir)
            staged_files: list[tuple[Path, Path]] = []
            extra_dirs: list[Path] = []
            staged_by_source: dict[tuple[int, int], Path] = {}

            if sdc_src is not None:
                # Read bytes and inode identity from one open descriptor, then reuse that
                # exact staged copy by (st_dev, st_ino) across every destination (including
                # hard-linked or nested `+incdir+` copies) so archive and parameters match.
                staged_sdc = stage_root / "sdc_input"
                sdc_fd = os.open(str(sdc_src), os.O_RDONLY)
                with os.fdopen(sdc_fd, "rb") as src_handle:
                    sdc_st = os.fstat(src_handle.fileno())
                    sdc_id = (sdc_st.st_dev, sdc_st.st_ino)
                    with staged_sdc.open("wb") as dst_handle:
                        shutil.copyfileobj(src_handle, dst_handle)
                os.chmod(staged_sdc, ensure_user_rw_mode(sdc_st.st_mode))
                with suppress(OSError):
                    os.utime(staged_sdc, ns=(sdc_st.st_atime_ns, sdc_st.st_mtime_ns))
                if not is_generated_sdc(staged_sdc):
                    sdc_target = origin_dir / sdc_src.name
                    needs_sdc_publish, _ = _claim_input(sdc_src, sdc_target, "SDC", src_id=sdc_id)
                    sdc_inputs = SdcInputs.from_file(staged_sdc)
                    staged_by_source[sdc_id] = staged_sdc
                    if needs_sdc_publish:
                        staged_files.append((staged_sdc, sdc_target))

            for index, (src_path, dst_path, src_id) in enumerate(extra_copies):
                override = staged_by_source.get(src_id)
                if override is not None:
                    staged_files.append((override, dst_path))
                else:
                    staged = stage_root / f"extra_{index}"
                    shutil.copy2(src_path, staged)
                    ensure_path_user_rw(staged)
                    staged_files.append((staged, dst_path))

            if frozen_filelist_plan is not None:
                fl_staged, extra_dirs = stage_filelist_freeze(
                    frozen_filelist_plan,
                    stage_root,
                    logger=workspace.logger,
                    staged_by_source=staged_by_source,
                )
                staged_files.extend(fl_staged)

            if staged_files or extra_dirs:
                publish_staged_files(
                    origin_dir,
                    staged_files,
                    extra_dirs=extra_dirs,
                    anchor=val_ctx.walk_anchor,
                    pinned_dirs=val_ctx.pinned_dirs,
                    allowed_symlink_dirs=val_ctx.allowed_symlink_dirs,
                )

    if frozen_filelist_plan is not None:
        log_filelist_freeze_summary(frozen_filelist_plan, workspace.logger)

    workspace.design.origin_def = def_target
    workspace.design.origin_verilog = verilog_target
    if filelist_target is not None:
        workspace.design.input_filelist = filelist_target
    if golden_target is not None:
        workspace.design.golden_verilog = golden_target
    if timing_parameters:
        workspace.parameters.data.update(timing_parameters)
    elif sdc_inputs is not None:
        workspace.parameters.data.update(sdc_inputs.parameters())
    # New inputs are frozen above; native entry points are generated from that
    # snapshot, never by reparsing the copied input during runtime refresh.
    workspace.pdk.sdc = None
    if spef_target is not None:
        workspace.pdk.spef = spef_target


def bind_frozen_filelist(workspace: Workspace) -> None:
    """Validate the staged RTL closure before publishing a fork or refresh."""
    origin = workspace.directory / "origin"
    declared = workspace.parameters.data.get("file_list")
    path = workspace.design.input_filelist
    if not path and not declared:
        path = origin / "filelist.f"
        if not path.is_file() or workspace.parameters.data.get("_input_mode") == "postSynthesis":
            return
    if declared:
        path = workspace.directory / declared
    if not path or not path_is_within(path, origin) or not path.is_file():
        raise FileNotFoundError(f"Missing frozen RTL filelist in origin: {path}")

    content = path.read_text(encoding="utf-8")
    sources = parse_filelist_content(content)
    if not sources:
        raise ValueError(f"Empty RTL filelist: {path}")
    for entries, check in ((sources, Path.is_file), (parse_incdir_content(content), Path.is_dir)):
        for entry in entries:
            target = Path(resolve_real_path(entry, str(path.parent)))
            if not path_is_within(target, origin) or not check(target):
                raise FileNotFoundError(f"Missing RTL source or include in {path}: {entry}")
    workspace.design.input_filelist = path
    workspace.parameters.data["file_list"] = str(path.relative_to(workspace.directory))
