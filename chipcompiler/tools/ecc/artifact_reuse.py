"""Reuse unchanged physical files while preserving step output freshness."""

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from chipcompiler.data.artifacts.names import SUBFLOW_FILENAME
from chipcompiler.data.handshake.codec import (
    REQ_FILE,
    RSP_FILE,
    load_request,
)
from chipcompiler.data.handshake.messages import DesignFiles, StepResponse
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.layout import WorkspaceStepBase as WorkspaceStep
from chipcompiler.storage.artifacts.handshake import resolve_verified_upstream_directory
from chipcompiler.utility.path import file_identity, has_gzip_magic, is_gzip_path

from .eccdb_module import EccModule


def existing_input_path(path: Path | None) -> str | None:
    if not path:
        return None

    path_text = os.fspath(path)
    compressed = is_gzip_path(path)
    gzip_path = path_text if compressed else f"{path_text}.gz"
    plain_path = path_text[:-3] if compressed else path_text

    if Path(gzip_path).is_file():
        return gzip_path
    if Path(plain_path).is_file():
        return plain_path

    return None


def existing_input_bundle(step: WorkspaceStep) -> Path | None:
    if step.input.db and (path := Path(step.input.db)).is_file():
        return path
    return None


def can_reuse_input_bundle(step: WorkspaceStep, module: EccModule) -> bool:
    bundle = existing_input_bundle(step)
    return bundle is not None and module.loaded_from_bundle(bundle)


def _producer_started_ns(producer: Path) -> int:
    try:
        return (producer / REQ_FILE).stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def _verified_producer(
    step: WorkspaceStep, bundle: Path
) -> tuple[DesignFiles, StepResponse, int] | None:
    if step.directory is None or bundle.parent.name != "output":
        return None
    producer = bundle.parent.parent
    request = load_request(step.directory)
    source = request.design_source
    design = request.inputs.design
    if source is None or design.db is None or design.db.resolve() != bundle:
        return None
    verified = resolve_verified_upstream_directory(request.workspace_directory, source)
    if verified is None:
        return None
    directory, response = verified
    if (
        directory.resolve() != producer
        or not response.design.db
        or response.design.db.resolve() != bundle
    ):
        return None
    published_ns = (producer / RSP_FILE).stat().st_mtime_ns
    if bundle.stat().st_mtime_ns > published_ns:
        return None
    return design, response, published_ns


def can_link_input_bundle(step: WorkspaceStep, source: Path) -> bool:
    """Only share immutable worker outputs with read-only consumers."""
    if step.name not in {
        StepEnum.STA,
        StepEnum.LVS,
        StepEnum.RCX,
        StepEnum.ANTENNA_CHECK,
        StepEnum.POWER_ANALYSIS,
        StepEnum.EMIR,
    }:
        return False
    try:
        return not source.is_symlink() and _verified_producer(step, source.resolve()) is not None
    except (OSError, ValueError):
        return False


def _sibling_export(
    output_dir: Path,
    source: Path | None,
    recorded: Path | None,
    destination: Path | None,
    started_ns: int,
    published_ns: int,
    *,
    case_insensitive_gzip: bool = False,
) -> Path | None:
    if destination is None or recorded is None:
        return None
    existing = existing_input_path(source)
    if existing is None:
        return None
    path = Path(existing).resolve()
    if (
        path != recorded.resolve()
        or path.parent != output_dir
        or not started_ns <= path.stat().st_mtime_ns <= published_ns
    ):
        return None
    # Legacy DEF writers could leave a mixed-case gzip path uncompressed.
    source_gzip = path.suffix == ".gz" or (
        case_insensitive_gzip and is_gzip_path(path) and has_gzip_magic(path)
    )
    destination_gzip = (
        is_gzip_path(destination) if case_insensitive_gzip else destination.suffix == ".gz"
    )
    if source_gzip != destination_gzip:
        return None
    return path


def reusable_design_exports(step: EccStep) -> DesignFiles:
    """Find sibling exports supported by the loaded bundle's producer records."""
    bundle = existing_input_bundle(step)
    if bundle is None:
        return DesignFiles()
    try:
        bundle = bundle.resolve()
        record = _verified_producer(step, bundle)
        if record is None:
            return DesignFiles()
        requested, response, published_ns = record
        output_dir = bundle.parent
        producer = output_dir.parent
        started_ns = _producer_started_ns(producer)
        markers = [producer / SUBFLOW_FILENAME, *producer.glob("feature/*.db.json")]
        published_ns = min(
            published_ns,
            max((path.stat().st_mtime_ns for path in markers if path.is_file()), default=0),
        )
        if bundle.stat().st_mtime_ns > published_ns:
            return DesignFiles()

        definition = None
        if requested.def_ == step.input.def_:
            definition = _sibling_export(
                output_dir,
                requested.def_,
                response.design.def_,
                step.output.def_,
                started_ns,
                published_ns,
                case_insensitive_gzip=True,
            )
        verilog = None
        if step.name != StepEnum.LVS and requested.verilog == step.input.verilog:
            verilog = _sibling_export(
                output_dir,
                requested.verilog,
                response.design.verilog,
                step.output.verilog,
                started_ns,
                published_ns,
            )
        return DesignFiles(def_=definition, verilog=verilog)
    except (OSError, ValueError):
        return DesignFiles()


def _published_sidecar(candidate: Path, earliest_ns: int, published_ns: int) -> Path | None:
    if (
        candidate.is_file()
        and candidate.resolve() == candidate
        and earliest_ns <= candidate.stat().st_mtime_ns <= published_ns
    ):
        return candidate
    return None


def reusable_thumbnail(step: WorkspaceStep, source: Path) -> Path | None:
    try:
        bundle = source.resolve()
        if record := _verified_producer(step, bundle):
            _, _, published_ns = record
            earliest_ns = max(bundle.stat().st_mtime_ns, _producer_started_ns(bundle.parent.parent))
            return _published_sidecar(bundle.with_name("thumbnail.png"), earliest_ns, published_ns)
    except (OSError, ValueError):
        pass
    return None


def reusable_db_summary(step: WorkspaceStep, source: Path) -> Path | None:
    try:
        bundle = source.resolve()
        if record := _verified_producer(step, bundle):
            _, response, published_ns = record
            summary = bundle.parent.parent / "feature" / f"{response.step}.db.json"
            return _published_sidecar(summary, bundle.stat().st_mtime_ns, published_ns)
    except (OSError, ValueError):
        pass
    return None


def copy_design_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        staged = Path(scratch) / destination.name
        shutil.copyfile(source, staged)
        staged.replace(destination)


def _copy_verified_design_file(
    source: Path,
    destination: Path,
    step: EccStep,
    module: EccModule,
    field: Literal["def_", "verilog"],
) -> bool:
    try:
        identity = file_identity(source)
        if (
            not can_reuse_input_bundle(step, module)
            or getattr(reusable_design_exports(step), field) != source
        ):
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as scratch:
            staged = Path(scratch) / destination.name
            shutil.copyfile(source, staged)
            if (
                not can_reuse_input_bundle(step, module)
                or file_identity(source) != identity
                or getattr(reusable_design_exports(step), field) != source
            ):
                return False
            staged.replace(destination)
    except OSError:
        return False
    return True


def save_design_files(step: EccStep, module: EccModule, *, reuse_inputs: bool) -> str | None:
    definition = step.output.def_
    verilog = step.output.verilog
    exports = (
        reusable_design_exports(step)
        if reuse_inputs and can_reuse_input_bundle(step, module)
        else DesignFiles()
    )
    copied_def = (
        definition is not None
        and exports.def_ is not None
        and _copy_verified_design_file(exports.def_, definition, step, module, "def_")
    )
    if not copied_def and module.def_save(def_path=step.output.def_ or "") is False:
        return "DEF"
    copied_verilog = (
        verilog is not None
        and exports.verilog is not None
        and _copy_verified_design_file(exports.verilog, verilog, step, module, "verilog")
    )
    if (
        not copied_verilog
        and module.verilog_save(output_verilog=step.output.verilog or "") is False
    ):
        return "Verilog"
    return None
