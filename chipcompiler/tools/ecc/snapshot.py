"""Publish the layout artifacts owned by a physical step."""

import os
import shutil
from collections.abc import Callable
from contextlib import ExitStack, suppress
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory

from chipcompiler.data.flow.controls import geometry_snapshot_codec
from chipcompiler.data.types import StepEnum
from chipcompiler.tools.chip_viewer import render_thumbnail
from chipcompiler.utility.binary_v3_toc import (
    BUNDLE_DOMAIN,
    PACK_CLOCK_TREE_POD,
    PACK_DRC_POD,
    inspect_binary_v3,
)
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.path import file_identity

from .artifact_reuse import can_link_input_bundle, existing_input_bundle, reusable_thumbnail
from .clock_tree import clock_tree_stage_for_step

_CODECS = {"none": 0, "zstd": 1, "zlib": 2}
# The viewer derives render shapes and overview tiles from these core chunks.
_LAYOUT_CHUNKS = frozenset(range(0x1, 0xC)) | {0x1001, 0x1002, 0x1003}


def _source_matches_module(module, source: Path) -> bool:
    if module is None:
        return True
    loaded_from_bundle = getattr(module, "loaded_from_bundle", None)
    return callable(loaded_from_bundle) and bool(loaded_from_bundle(source))


def _publish_outputs(
    outputs: list[tuple[Path | None, Path]], before_publish: Callable[[], bool] | None
) -> bool:
    with ExitStack() as scratch, ExitStack() as rollback:
        backups: dict[Path, Path] = {}
        for _, output in outputs:
            if output.exists() or output.is_symlink():
                backup_dir = Path(scratch.enter_context(TemporaryDirectory(dir=output.parent)))
                backup = backup_dir / output.name
                try:
                    os.link(output, backup, follow_symlinks=False)
                except OSError:
                    if output.is_symlink():
                        os.symlink(os.readlink(output), backup)
                    elif output.is_file():
                        shutil.copy2(output, backup)
                    else:
                        raise
                backups[output] = backup

        if before_publish is not None and not before_publish():
            return False
        for staged, output in outputs:
            if staged is None:
                output.unlink(missing_ok=True)
            else:
                staged.replace(output)
            if backup := backups.get(output):
                rollback.callback(backup.replace, output)
            else:
                rollback.callback(output.unlink, missing_ok=True)
        rollback.pop_all()
    return True


def save_eccdb_snapshot(
    workspace,
    step,
    module,
    *,
    reuse_inputs: bool = False,
    before_publish: Callable[[], bool] | None = None,
    extra_outputs: tuple[tuple[Path, Path], ...] = (),
) -> bool:
    """Publish the snapshot and any staged siblings after caller validation.

    With no module, return False if copying cannot supply the snapshot.
    """
    output = step.output
    if output.db is None:
        raise ValueError(f"EccDB snapshot output is not configured for {step.name}")
    source = existing_input_bundle(step) if reuse_inputs else None
    clock_stage = clock_tree_stage_for_step(workspace, step.name)
    codec = geometry_snapshot_codec(workspace)
    reusable_source: Path | None = None
    toc = None
    image = Path(output.image) if output.image else None
    upstream_image = None
    source_identity = None
    upstream_image_identity = None
    if source is not None and _source_matches_module(module, source):
        with suppress(OSError):
            source_identity = file_identity(source)
            if step.name != StepEnum.DRC:
                with suppress(OSError, ValueError):
                    toc = inspect_binary_v3(source)
            if image is not None and (candidate := reusable_thumbnail(step, source)) is not None:
                upstream_image_identity = file_identity(candidate)
                upstream_image = candidate
    if (
        toc is not None
        and clock_stage is None
        and PACK_DRC_POD not in toc.chunks
        and PACK_CLOCK_TREE_POD not in toc.chunks
        and toc.domain == BUNDLE_DOMAIN
        and all(toc.has_chunk(kind) for kind in _LAYOUT_CHUNKS)
        and all(entry.codec == _CODECS[codec] for entry in toc.chunks.values())
    ):
        reusable_source = source

    needs_render = image is not None and upstream_image is None
    if module is None and (reusable_source is None or needs_render):
        return False

    destination = Path(output.db)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        staged = Path(stack.enter_context(TemporaryDirectory(dir=destination.parent)))
        bundle = staged / destination.name
        copied = False
        if reusable_source is not None and toc is not None:
            try:
                if module is not None and can_link_input_bundle(step, reusable_source):
                    link_or_copy_atomic(reusable_source, bundle)
                else:
                    shutil.copyfile(reusable_source, bundle)
                copied = (
                    _source_matches_module(module, reusable_source)
                    and file_identity(reusable_source) == source_identity
                    and inspect_binary_v3(bundle) == toc
                )
                if copied and module is None:
                    from .eccdb_module import database_type

                    # Exercise the native TOC reader and global view without restoring routing.
                    database_type().open_binary(bundle, load_mask="global_only").info()
            except (OSError, ValueError, RuntimeError):
                copied = False
            if not copied:
                # Never rewrite a staged hardlink when the producer changed during reuse.
                bundle.unlink(missing_ok=True)
                upstream_image = None
        if not copied:
            if module is None:
                return False
            if step.name != StepEnum.DRC:
                detach = getattr(module, "detach_drc_pack", None)
                if callable(detach):
                    detach(known_present=toc is not None and PACK_DRC_POD in toc.chunks)
            if clock_stage is None:
                clear = getattr(module, "clear_clock_tree", None)
                if callable(clear):
                    clear()
            if module.save_data(bundle, codec=codec) is False or not bundle.is_file():
                return False
        thumbnail = None
        if image is not None:
            image.parent.mkdir(parents=True, exist_ok=True)
            image_scratch = Path(stack.enter_context(TemporaryDirectory(dir=image.parent)))
            thumbnail = image_scratch / image.name
            thumbnail_copied = False
            if source is not None and upstream_image is not None:
                try:
                    if copied or _source_matches_module(module, source):
                        shutil.copyfile(upstream_image, thumbnail)
                        thumbnail_copied = (
                            _source_matches_module(module, source)
                            and reusable_thumbnail(step, source) == upstream_image
                            and file_identity(source) == source_identity
                            and file_identity(upstream_image) == upstream_image_identity
                        )
                except OSError:
                    thumbnail_copied = False
            if not thumbnail_copied:
                if module is None:
                    return False
                thumbnail.unlink(missing_ok=True)
                try:
                    if not render_thumbnail(bundle, thumbnail):
                        thumbnail = None
                except (OSError, RuntimeError, SubprocessError) as error:
                    if step.name != StepEnum.HARDEN.value:
                        raise
                    workspace.logger.warning("Harden thumbnail unavailable: %s", error)
                    thumbnail = None
        return _publish_outputs(
            [
                (bundle, destination),
                (thumbnail, image or destination.with_name("thumbnail.png")),
                *extra_outputs,
            ],
            before_publish,
        )
