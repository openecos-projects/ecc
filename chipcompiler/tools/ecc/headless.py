"""Preserve only the parts of a physical snapshot that DEF cannot reproduce."""

import json
import os
import uuid
from pathlib import Path

from chipcompiler.data.flow.controls import geometry_mode
from chipcompiler.data.handshake.codec import REQ_FILE, load_request
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.tools.geometry import copy_clock_tree, declared_def, sidecars_path
from chipcompiler.utility.file import write_text_atomic


def headless_requested(workspace) -> bool:
    # Replay freezes the shared manifest before a viewer can materialize it.
    return geometry_mode(workspace) == "lazy" and not (
        os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1"
        or os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    )


def save_headless(
    step: EccStep,
    module,
    stage: str | None,
    graph: dict | None,
    *,
    skip_thumbnail: bool = False,
    native_tree: dict[str, Path] | None = None,
) -> bool:
    manifest = step.output.geometry_manifest
    if not step.directory or not manifest or not step.output.def_:
        raise ValueError("Headless geometry requires a declared step output and DEF")
    output = step.directory / "output"
    if (
        manifest.parent != output / "geometry"
        or manifest.parent.is_symlink()
        or output.is_symlink()
    ):
        raise ValueError("Unsafe headless geometry directory")
    relative = step.output.def_.relative_to(output).as_posix()
    declared_def(output, relative)
    if (step.directory / REQ_FILE).exists():
        request = load_request(step.directory)
        if request.step != step.name or request.directory != step.directory:
            raise ValueError("Mismatched headless geometry request")
        attempt = request.attempt_id
    else:
        attempt = uuid.uuid4().hex
    sidecars = sidecars_path(output, attempt)
    sidecars.mkdir(parents=True)
    if step.output.image and not skip_thumbnail:
        module.thumbnail_save(step.output.image)
    if step.name == StepEnum.DRC.value:
        drc = sidecars / "geometry.drc.gdisplay"
        if (
            not module.ecc.export_geometry_drc_display(str(drc))
            or not drc.is_file()
            or not drc.stat().st_size
        ):
            raise OSError("DRC display export failed")
    if native_tree:
        destination = sidecars / "clock_tree"
        destination.mkdir()
        copy_clock_tree(native_tree, destination)
    elif stage is not None:
        write_text_atomic(
            sidecars / "clock_tree_request.json", json.dumps({"stage": stage, "graph": graph})
        )
    marker: dict[str, object] = {
        "mode": "headless",
        "schema_version": 2,
        "step": step.name,
        "attempt_id": attempt,
        "def": relative,
        "sidecars_dir": sidecars.relative_to(output).as_posix(),
        "ready": True,
    }
    manifest.parent.mkdir(exist_ok=True)
    # An earlier eager or materialized attempt must not win display discovery.
    manifest.unlink(missing_ok=True)
    write_text_atomic(manifest.with_name("headless.json"), json.dumps(marker))
    return True
