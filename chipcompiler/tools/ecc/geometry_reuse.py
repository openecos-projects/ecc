"""Publish immutable products from the precise design accepted by a read-only worker."""

import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_FILENAME
from chipcompiler.data.handshake.codec import load_request
from chipcompiler.data.handshake.messages import ResponseStatus
from chipcompiler.data.types import SkippableStepEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.storage.artifacts.handshake import load_verified_response
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.file import write_text_atomic

logger = logging.getLogger(__name__)

REUSABLE_GEOMETRY_STEPS = frozenset(
    {
        StepEnum.LVS,
        StepEnum.ANTENNA_CHECK,
        StepEnum.RCX,
        StepEnum.STA,
        StepEnum.POWER_ANALYSIS,
        StepEnum.EMIR,
    }
)
REUSABLE_DESIGN_STEPS = REUSABLE_GEOMETRY_STEPS | {StepEnum.DRC}
_BASE = frozenset(
    [
        "meta",
        "shapes",
        "owners",
        "payload",
        "names",
        "name_index",
        "sidmap",
        "delta",
        "view",
        "layers",
        "sites",
        "masters",
        "vias",
        "grids",
        "connectivity",
        "nets",
        "buses",
        "groups",
    ]
)


def accepted_design(
    workspace: Workspace, step: EccStep, *, filler_only: bool = False
) -> Path | None:
    """Use the parent's FlowInputResolver decision, never a guessed preceding step."""
    if not step.directory or not step.input.def_:
        return None
    try:
        request = load_request(step.directory)
        link = request.design_source
        if (
            link is None
            or not link.attempt_id
            or request.step != step.name
            or request.tool != step.tool
            or request.workspace_directory != workspace.directory
            or request.directory != step.directory
            or step.directory.resolve() != workspace.directory.resolve() / step.directory.name
            or (step.directory / "output").is_symlink()
        ):
            return None
        root = workspace.directory / link.step_directory
        output = root / "output"
        if (
            root == step.directory
            or output.resolve() != workspace.directory.resolve() / root.name / "output"
        ):
            return None
        response = load_verified_response(
            root,
            expected_attempt_id=link.attempt_id,
            expected_manifest_sha256=link.manifest_sha256,
            expected_step=StepEnum.FILLER.value if filler_only else None,
            require_success=True,
            require_committed=link.require_committed,
        )
        if (
            response is None
            or response.status != ResponseStatus.SUCCESS
            or response.attempt_id != link.attempt_id
            or (filler_only and response.step != StepEnum.FILLER)
        ):
            return None
        inputs = request.inputs.design
        database = step.input.db
        if (
            database
            and database.exists()
            and (database != inputs.db or database != response.design.db)
        ):
            return None
        pairs: list[tuple[Path | None, Path | None, Path | None]] = [
            (step.input.def_, inputs.def_, response.design.def_)
        ]
        if step.name in REUSABLE_DESIGN_STEPS:
            pairs.append((step.input.verilog, inputs.verilog, response.design.verilog))
        for path, requested, published in pairs:
            if (
                not path
                or path != requested
                or path != published
                or path.parent != output
                or path.is_symlink()
                or not path.is_file()
                or path.stat().st_size == 0
            ):
                return None
        return output
    except (OSError, ValueError, RuntimeError):
        return None


def publish_reused_design_files(workspace: Workspace, step: EccStep) -> bool:
    # Only these worker operations leave the physical design unchanged.
    if (
        not step.directory
        or step.name not in REUSABLE_DESIGN_STEPS
        or accepted_design(workspace, step) is None
    ):
        return False
    if not (step.input.def_ and step.input.verilog and step.output.def_ and step.output.verilog):
        return False
    if (
        step.output.def_.parent != step.directory / "output"
        or step.output.verilog.parent != step.directory / "output"
        or step.input.def_.suffix != step.output.def_.suffix
        or step.input.verilog.suffix != step.output.verilog.suffix
    ):
        return False
    try:
        link_or_copy_atomic(step.input.def_, step.output.def_)
        link_or_copy_atomic(step.input.verilog, step.output.verilog)
        return True
    except OSError:
        logger.warning("Cannot reuse design files for %s", step.name, exc_info=True)
        return False


def _base_files(geometry: Path) -> tuple[dict[str, str], dict[str, Path]]:
    manifest = geometry / GEOMETRY_MANIFEST_FILENAME
    if geometry.is_symlink() or manifest.is_symlink():
        raise ValueError("Unexpected geometry symlink")
    fields = {}
    sources = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        key, value = line.split("=", 1)
        if not key or key in fields:
            raise ValueError("Invalid geometry key")
        if key.startswith(("clock_tree_", "display.")) or key == "drc":
            continue
        fields[key] = value
        if key in _BASE:
            relative = Path(value)
            source = geometry / relative
            if (
                len(relative.parts) != 3
                or relative.parts[0] != "epochs"
                or ".." in relative.parts
                or source.resolve() != geometry.resolve() / relative
                or not source.is_file()
            ):
                raise ValueError(f"Invalid geometry file {source}")
            sources[key] = source
    if (
        sources.keys() != _BASE
        or len({p.name for p in sources.values()}) != len(sources)
        or int(fields.get("active_epoch", "0")) <= 0
        or int(fields.get("schema_version", "0")) <= 0
    ):
        raise ValueError("Incomplete base geometry")
    return fields, sources


def publish_reused_geometry(
    workspace: Workspace,
    step: EccStep,
    *,
    drc_display_exporter: Callable[[str], bool] | None = None,
) -> bool:
    if step.name == StepEnum.DRC:
        if not callable(drc_display_exporter):
            return False
    elif step.name not in REUSABLE_GEOMETRY_STEPS | {
        StepEnum.HARDEN,
        SkippableStepEnum.POST_ROUTE_LEC,
    }:
        return False
    output = accepted_design(workspace, step)
    geometry = step.output.geometry
    if (
        not output
        or not geometry
        or not step.directory
        or geometry != step.directory / "output/geometry"
    ):
        return False
    epoch = None
    try:
        if (
            geometry.resolve() != step.directory.resolve() / "output/geometry"
            or (geometry / "epochs").is_symlink()
        ):
            return False
        fields, sources = _base_files(output / "geometry")
        generation = str(time.time_ns())
        destination = geometry / "epochs" / generation
        destination.mkdir(parents=True)
        epoch = destination
        fields["active_epoch"] = generation
        for key, source in sources.items():
            target = epoch / source.name
            link_or_copy_atomic(source, target)
            fields[key] = target.relative_to(geometry).as_posix()
        if step.name == StepEnum.DRC and drc_display_exporter:
            drc = epoch / "geometry.drc.gdisplay"
            if (
                drc.exists()
                or not drc_display_exporter(str(drc))
                or not drc.is_file()
                or not drc.stat().st_size
            ):
                raise ValueError("DRC display export failed")
            fields["drc"] = drc.relative_to(geometry).as_posix()
        if step.output.image:
            if step.output.image.parent != geometry.parent:
                raise ValueError("Unexpected thumbnail destination")
            images = list(output.glob("*.png"))
            if len(images) == 1 and not images[0].is_symlink():
                link_or_copy_atomic(images[0], step.output.image)
            else:
                step.output.image.unlink(missing_ok=True)
        write_text_atomic(
            geometry / GEOMETRY_MANIFEST_FILENAME, "".join(f"{k}={v}\n" for k, v in fields.items())
        )
        return True
    except Exception as exc:
        if epoch:
            shutil.rmtree(epoch, ignore_errors=True)
        logger.warning("Cannot reuse geometry for %s: %s", step.name, exc)
        return False
