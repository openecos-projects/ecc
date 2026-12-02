"""Publish the layout artifacts owned by a physical step."""

import shutil
from contextlib import ExitStack, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data import StepEnum
from chipcompiler.data.flow.options import geometry_snapshot_codec

from .artifact_reuse import existing_input_bundle, reusable_thumbnail
from .binary_v3_toc import BUNDLE_DOMAIN, inspect_binary_v3, verify_binary_v3
from .clock_tree import clock_tree_stage_for_step

_CODECS = {"none": 0, "zstd": 1, "zlib": 2}
_DRC_PACK = 0x000E
_CLOCK_TREE_PACK = 0x000F
# Required chunks for a full bundle in BinaryV3Archive::load.
_LAYOUT_CHUNKS = frozenset(range(0x1, 0xE)) | {0x1001, 0x1002, 0x1003}


def save_eccdb_snapshot(workspace, step, module, *, reuse_inputs: bool = False) -> bool:
    """Publish a snapshot. With no module, return False if copying cannot supply it."""
    output = step.output
    if output.db is None:
        raise ValueError(f"EccDB snapshot output is not configured for {step.name}")
    source = existing_input_bundle(step) if reuse_inputs else None
    clock_stage = clock_tree_stage_for_step(workspace, step.name)
    codec = geometry_snapshot_codec(workspace)
    reusable_source: Path | None = None
    toc = None
    if source is not None and step.name != StepEnum.DRC:
        with suppress(OSError, ValueError):
            toc = inspect_binary_v3(source)
    if toc is not None:
        has_drc = _DRC_PACK in toc.chunks
        if has_drc and module is not None:
            module.eccdb_database.packs.clear_drc_violations()
        if (
            clock_stage is None
            and not has_drc
            and _CLOCK_TREE_PACK not in toc.chunks
            and toc.domain == BUNDLE_DOMAIN
            and toc.chunks.keys() >= _LAYOUT_CHUNKS
            and all(
                toc.chunks[kind].schema == 1 and toc.chunks[kind].stored_bytes > 0
                for kind in _LAYOUT_CHUNKS
            )
            and all(entry.codec == _CODECS[codec] for entry in toc.chunks.values())
        ):
            reusable_source = source

    image = Path(output.image) if output.image else None
    upstream_image = (
        reusable_thumbnail(step, source) if source is not None and image is not None else None
    )
    needs_render = image is not None and upstream_image is None
    if module is None and (reusable_source is None or needs_render):
        return False

    destination = Path(output.db)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        staged = Path(stack.enter_context(TemporaryDirectory(dir=destination.parent)))
        bundle = staged / destination.name
        if reusable_source is not None:
            shutil.copyfile(reusable_source, bundle)
            if module is None:
                from .eccdb_module import database_type

                try:
                    staged_toc = inspect_binary_v3(bundle)
                    if staged_toc != toc:
                        return False
                    verify_binary_v3(bundle, staged_toc)
                    # Exercise the native TOC reader and global view without restoring routing.
                    database_type().open_binary(bundle, load_mask="global_only").info()
                except (OSError, ValueError, RuntimeError):
                    return False
        else:
            assert module is not None
            if clock_stage is None:
                clear = getattr(module, "clear_clock_tree", None)
                if callable(clear):
                    clear()
            if module.save_data(bundle, codec=codec) is False:
                return False
        if image is not None:
            image.parent.mkdir(parents=True, exist_ok=True)
            image_scratch = Path(stack.enter_context(TemporaryDirectory(dir=image.parent)))
            thumbnail = image_scratch / image.name
            if upstream_image is not None:
                shutil.copyfile(upstream_image, thumbnail)
            else:
                assert module is not None
                module.render_thumbnail_png(thumbnail)
            bundle.replace(destination)
            thumbnail.replace(image)
        else:
            bundle.replace(destination)
            (destination.parent / "thumbnail.png").unlink(missing_ok=True)
    return True
