#!/usr/bin/env python

"""Filelist freezing for workspace creation.

``copy_filelist_with_sources`` copies a filelist plus every referenced
source file and include directory into ``workspace/origin/``, preserving
the layout relative to the filelist for contained entries, anchoring
external (absolute or parent-relative ``..``) entries inside
``workspace/origin/`` with duplicate-basename disambiguation, and
rewriting those external entries so frozen runs never write outside or
depend on the original project tree.
"""

import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility.file import (
    default_file_mode,
    ensure_path_user_rw,
    ensure_user_rw_mode,
    publish_staged_files,
    read_text_and_mode,
)
from chipcompiler.utility.filelist import (
    MaterializedFilelist,
    disambiguate_name,
    filelist_base_dir,
    needs_filelist_path_rewrite,
    parse_filelist_content,
    parse_incdir_content,
    resolve_entry_path,
    resolve_real_path,
    rewrite_incdir_line,
    rewrite_source_line,
    safe_relative_alias,
    walk_include_tree,
)

from .origin_validation import (
    OriginValidationContext,
    destination_slot,
    validate_dir_destination,
    validate_file_destination,
    validate_origin_dir,
)


@dataclass(frozen=True)
class FrozenFilelistPlan:
    """Validated filelist freeze plan ready to stage and publish into ``origin/``."""

    walk_anchor: Path
    origin_dir: Path
    new_filelist: Path
    filelist_mode: int
    rendered_filelist: str
    planned_sources: tuple[tuple[str, str, str, tuple[int, int]], ...]
    planned_incdir_files: tuple[tuple[str, str, str, tuple[int, int]], ...]
    planned_dirs: tuple[str, ...]
    resolved_file_sources: tuple[tuple[Path, tuple[int, int] | None], ...]
    slot_file_sources: tuple[tuple[Path, tuple[int, int] | None], ...]
    resolved_required_dirs: frozenset[Path]
    pinned_dirs: tuple[tuple[Path, tuple[int, int]], ...]
    allowed_symlink_dirs: frozenset[Path]
    stats: dict[str, int]


def source_identity(path: str | Path) -> tuple[int, int]:
    """Return the canonical ``(st_dev, st_ino)`` identity of *path*."""
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


def _entry_basename(entry: str, fallback_abs: str) -> str:
    """Return the named leaf of *entry* when concrete, else the basename of *fallback_abs*."""
    name = os.path.basename(entry.rstrip(os.sep))
    if name not in ("", ".", ".."):
        return name
    return os.path.basename(fallback_abs.rstrip(os.sep))


def _path_ancestors(paths: Iterable[str]) -> set[str]:
    """Return all non-trivial parent directories of *paths*."""
    ancestors: set[str] = set()
    for rel in paths:
        cursor = os.path.dirname(rel)
        while cursor and cursor not in (".", os.sep):
            ancestors.add(cursor)
            parent = os.path.dirname(cursor)
            if parent == cursor:
                break
            cursor = parent
    return ancestors


def _walk_cached(
    real_abs: str,
    cache: dict[str, list[tuple[Path, Path]]],
) -> list[tuple[Path, Path]]:
    """Walk *real_abs* at most once per freeze call."""
    walked = cache.get(real_abs)
    if walked is None:
        walked = walk_include_tree(real_abs)
        cache[real_abs] = walked
    return walked


def _contained_relative(entry: str, filelist_base: str, filelist_dir: Path) -> str | None:
    """Relative destination in ``origin/`` if *entry* resolves within *filelist_dir*, else None.

    Follows symlinks before ``..`` when checking containment while preserving
    safe normalized alias spellings (including parent-directory symlinks such as
    ``alias/sub/../defs.vh`` when ``alias/defs.vh`` identifies the same target)
    so HDL `` `include `` references remain valid in the frozen workspace.
    """
    if os.path.isabs(entry):
        return None
    resolved = Path(resolve_real_path(entry, filelist_base))
    if not resolved.is_relative_to(filelist_dir):
        return None
    alias = safe_relative_alias(entry, filelist_base, resolved)
    if alias is not None:
        return alias
    named = Path(resolve_entry_path(entry, filelist_base))
    return str(named.relative_to(filelist_dir)) if named.is_relative_to(filelist_dir) else None


def _collect_in_tree_incdir_files(
    incdir_paths: list[str],
    filelist_base: str,
    filelist_dir: Path,
    real_filelist: str,
    walked_incdirs: dict[str, list[tuple[Path, Path]]],
    incdir_dests: Mapping[str, str] | None = None,
) -> set[str]:
    """Return every relative destination claimed by in-tree ``+incdir+`` trees."""
    claimed: set[str] = set()
    for incdir_path in incdir_paths:
        real_abs = resolve_real_path(incdir_path, filelist_base)
        if not os.path.isdir(real_abs):
            continue
        contained = (
            incdir_dests.get(incdir_path) if incdir_dests else None
        ) or _contained_relative(incdir_path, filelist_base, filelist_dir)
        if contained is None:
            continue
        for src_path, rel_in_incdir in _walk_cached(real_abs, walked_incdirs):
            if os.path.realpath(src_path) == real_filelist:
                continue
            claimed.add(os.path.normpath(os.path.join(contained, str(rel_in_incdir))))
    return claimed


def prepare_filelist_freeze(
    input_filelist: str,
    workspace_dir: str,
    logger=None,
    *,
    origin_dir: Path | None = None,
    validation_ctx: OriginValidationContext | None = None,
    filelist_plan: MaterializedFilelist | None = None,
    rendered_input: str | None = None,
) -> FrozenFilelistPlan:
    """Plan, validate, and render a filelist freeze without writing to ``origin/``."""
    filelist_str = str(input_filelist)
    source_dests: Mapping[str, str] | None = None
    incdir_dests: Mapping[str, str] | None = None
    if filelist_plan is not None:
        if os.path.realpath(filelist_plan.path) != os.path.realpath(filelist_str):
            raise ValueError(
                f"filelist_plan path {filelist_plan.path} does not match {filelist_str}"
            )
        source_dests = filelist_plan.source_dests
        incdir_dests = filelist_plan.incdir_dests
    origin_dir_path = (
        Path(os.path.join(workspace_dir, "origin")) if origin_dir is None else origin_dir
    )
    origin_dir_str = str(origin_dir_path)
    val_ctx = (
        validate_origin_dir(origin_dir_path, Path(workspace_dir))
        if validation_ctx is None
        else validation_ctx
    )
    origin_root = val_ctx.origin_root
    filelist_base = filelist_base_dir(filelist_str)
    filelist_dir = Path(filelist_base)
    real_filelist = os.path.realpath(filelist_str)
    filelist_name = os.path.basename(filelist_str)
    rewritten_sources: dict[str, str] = {}
    rewritten_incdirs: dict[str, str] = {}
    external_sources: dict[tuple[str, str], str] = {}
    external_incdirs: dict[tuple[str, str], str] = {}
    walked_incdirs: dict[str, list[tuple[Path, Path]]] = {}
    stats = {"copied": 0, "missing": 0, "incdir_copied": 0, "incdir_skipped": 0}

    try:
        if rendered_input is None:
            raw_text, raw_mode = read_text_and_mode(filelist_str)
            filelist_mode = ensure_user_rw_mode(raw_mode)
        else:
            raw_text, filelist_mode = rendered_input, default_file_mode()
        source_files = parse_filelist_content(raw_text)
        incdir_paths = parse_incdir_content(raw_text)
    except Exception as e:
        if logger:
            logger.error(f"Failed to parse filelist {filelist_str}: {e}")
        raise

    def _planned_source_contained(entry: str) -> str | None:
        mapped = source_dests.get(entry) if source_dests else None
        return (
            mapped
            if mapped is not None
            else _contained_relative(entry, filelist_base, filelist_dir)
        )

    def _planned_incdir_contained(entry: str) -> str | None:
        mapped = incdir_dests.get(entry) if incdir_dests else None
        return (
            mapped
            if mapped is not None
            else _contained_relative(entry, filelist_base, filelist_dir)
        )

    reserved_in_tree = (
        {filelist_name}
        | {c for p in source_files if (c := _planned_source_contained(p)) is not None}
        | _collect_in_tree_incdir_files(
            incdir_paths,
            filelist_base,
            filelist_dir,
            real_filelist,
            walked_incdirs,
            incdir_dests=incdir_dests,
        )
    )
    reserved_incdir_roots = {
        c.split(os.sep, 1)[0]
        for p in incdir_paths
        if (c := _planned_incdir_contained(p)) not in (None, ".")
    }
    reserved_dirs = reserved_incdir_roots | _path_ancestors(reserved_in_tree)

    planned_dests: dict[str, str] = {}
    planned_sources: list[tuple[str, str, str, tuple[int, int]]] = []
    planned_incdir_files: list[tuple[str, str, str, tuple[int, int]]] = []
    planned_dirs: set[str] = set()
    planned_dir_sources: dict[str, str] = {}
    planned_incdir_anchors: set[str] = set()

    for src_path in source_files:
        real_abs = resolve_real_path(src_path, filelist_base)

        if not os.path.exists(real_abs):
            if logger:
                logger.warning(f"File not found (skipping): {real_abs}")
            stats["missing"] += 1
            continue

        contained = _planned_source_contained(src_path)
        if contained is None:
            ext_key = (real_abs, _entry_basename(src_path, real_abs))
            if ext_key in external_sources:
                rewritten_sources[src_path] = external_sources[ext_key]
                if logger:
                    logger.debug(f"Skipping duplicate external source: {real_abs}")
                continue
            base_name = ext_key[1]
            taken = (
                set(planned_dests)
                | reserved_in_tree
                | reserved_dirs
                | _path_ancestors(planned_dests)
            )
            rel_path = disambiguate_name(
                base_name,
                real_abs,
                taken,
                kind="sources",
            )
            if rel_path != base_name and logger:
                logger.info(f"Disambiguating duplicate basename: {real_abs} -> {rel_path}")
            external_sources[ext_key] = rel_path
            rewritten_sources[src_path] = rel_path
        else:
            rel_path = contained
            if needs_filelist_path_rewrite(src_path, rel_path):
                rewritten_sources[src_path] = rel_path
            if rel_path in planned_dests:
                if os.path.samefile(planned_dests[rel_path], real_abs):
                    if logger:
                        logger.debug(f"Skipping duplicate: {rel_path}")
                    continue
                raise ValueError(f"filelist destination collision on {rel_path}: {real_abs}")

        planned_dests[rel_path] = real_abs
        planned_sources.append((real_abs, rel_path, src_path, source_identity(real_abs)))

    for incdir_path in incdir_paths:
        real_abs = resolve_real_path(incdir_path, filelist_base)

        if not os.path.exists(real_abs):
            if logger:
                logger.warning(f"Include directory not found: {real_abs}")
            continue

        if not os.path.isdir(real_abs):
            if logger:
                logger.warning(f"Include path is not a directory: {real_abs}")
            continue

        contained = _planned_incdir_contained(incdir_path)
        incdir_anchor = ""
        if contained is None:
            ext_key = (real_abs, _entry_basename(incdir_path, real_abs))
            if ext_key in external_incdirs:
                rewritten_incdirs[incdir_path] = external_incdirs[ext_key]
                if logger:
                    logger.debug(f"Skipping duplicate external +incdir+: {real_abs}")
                continue
            # Anchor external include dirs directly inside origin/ and never
            # merge distinct directories or shadow in-tree entries/dirs.
            base_name = ext_key[1]
            occupied = set(planned_dests) | reserved_in_tree
            taken = (
                occupied
                | reserved_dirs
                | planned_incdir_anchors
                | {p.split(os.sep, 1)[0] for p in occupied}
            )
            incdir_anchor = disambiguate_name(
                base_name,
                real_abs,
                taken,
                kind="include directories",
            )
            if incdir_anchor != base_name and logger:
                logger.info(f"Disambiguating include anchor: {real_abs} -> {incdir_anchor}")
            external_incdirs[ext_key] = incdir_anchor
            rewritten_incdirs[incdir_path] = incdir_anchor
            planned_incdir_anchors.add(incdir_anchor)
            planned_dirs.add(incdir_anchor)
            planned_dir_sources[incdir_anchor] = real_abs
        else:
            if contained != ".":
                planned_dirs.add(contained)
            planned_dir_sources[contained] = real_abs
            if needs_filelist_path_rewrite(incdir_path, contained):
                rewritten_incdirs[incdir_path] = contained

        for src_path_obj, rel_in_incdir in _walk_cached(real_abs, walked_incdirs):
            src_file = str(src_path_obj)
            src_real = os.path.realpath(src_file)
            if src_real == real_filelist:
                continue
            if contained is None:
                rel_from_filelist = os.path.join(incdir_anchor, str(rel_in_incdir))
            else:
                rel_from_filelist = os.path.normpath(os.path.join(contained, str(rel_in_incdir)))

            if rel_from_filelist in planned_dests:
                if os.path.samefile(planned_dests[rel_from_filelist], src_real):
                    stats["incdir_skipped"] += 1
                    if logger:
                        logger.debug(f"Skipping duplicate from +incdir: {rel_from_filelist}")
                    continue
                raise ValueError(
                    f"filelist include destination collision on {rel_from_filelist}: {src_file}"
                )

            planned_dests[rel_from_filelist] = src_real
            planned_incdir_files.append(
                (src_real, rel_from_filelist, f"+incdir/{src_file}", source_identity(src_real))
            )

    if filelist_name in planned_dests:
        raise ValueError(f"filelist entry collides with published filelist: {filelist_name}")
    planned_dests_with_filelist = {**planned_dests, filelist_name: real_filelist}
    required_dirs = (
        _path_ancestors(planned_dests_with_filelist) | planned_dirs | _path_ancestors(planned_dirs)
    )
    for rel_path in planned_dests_with_filelist:
        if rel_path in required_dirs:
            raise ValueError(f"filelist destination collides with a required directory: {rel_path}")

    new_filelist = os.path.join(origin_dir_str, filelist_name)
    resolved_identities: dict[Path, tuple[int, int] | None] = {}
    slot_identities: dict[Path, tuple[int, int] | None] = {}
    new_filelist_resolved = validate_file_destination(new_filelist, val_ctx, filelist_str)
    new_filelist_slot = destination_slot(Path(new_filelist))
    resolved_identities[new_filelist_resolved] = None
    slot_identities[new_filelist_slot] = None

    def _register_file_destination(dst: str, src_id: tuple[int, int], context: str) -> None:
        resolved_dst = validate_file_destination(dst, val_ctx, context)
        slot = destination_slot(Path(dst))
        for table, key in ((resolved_identities, resolved_dst), (slot_identities, slot)):
            if key in table:
                existing_src = table[key]
                if existing_src is None or existing_src != src_id:
                    raise ValueError(
                        f"multiple distinct inputs resolve to the same destination: {resolved_dst}"
                    )
        resolved_identities[resolved_dst] = src_id
        slot_identities[slot] = src_id

    for _real_abs, rel_path, src_path, src_id in planned_sources:
        _register_file_destination(os.path.join(origin_dir_str, rel_path), src_id, src_path)
    for _src_real, rel_from_filelist, context, src_id in planned_incdir_files:
        _register_file_destination(os.path.join(origin_dir_str, rel_from_filelist), src_id, context)

    resolved_dir_identities: dict[Path, str] = {}
    for rel_dir in sorted(planned_dir_sources):
        src_dir_real = planned_dir_sources[rel_dir]
        target_dir = origin_dir_str if rel_dir == "." else os.path.join(origin_dir_str, rel_dir)
        resolved_dir = validate_dir_destination(target_dir, val_ctx, rel_dir)
        existing_dir_src = resolved_dir_identities.get(resolved_dir)
        if existing_dir_src is not None and not os.path.samefile(existing_dir_src, src_dir_real):
            raise ValueError(
                f"distinct include directories resolve to the same destination: {resolved_dir}"
            )
        resolved_dir_identities[resolved_dir] = src_dir_real

    resolved_required_dirs: set[Path] = {
        resolved_dir for resolved_dir in resolved_dir_identities if resolved_dir != origin_root
    }
    for resolved_path in (*resolved_identities, *slot_identities, *resolved_required_dirs):
        cursor = resolved_path.parent
        while (
            cursor != origin_root and cursor.is_relative_to(origin_root) and cursor.parent != cursor
        ):
            resolved_required_dirs.add(cursor)
            cursor = cursor.parent

    rendered_filelist = _render_frozen_filelist(
        raw_text,
        rewritten_sources,
        rewritten_incdirs,
        logger,
    )
    return FrozenFilelistPlan(
        walk_anchor=val_ctx.walk_anchor,
        origin_dir=origin_dir_path,
        new_filelist=Path(new_filelist),
        filelist_mode=filelist_mode,
        rendered_filelist=rendered_filelist,
        planned_sources=tuple(planned_sources),
        planned_incdir_files=tuple(planned_incdir_files),
        planned_dirs=tuple(sorted(planned_dirs)),
        resolved_file_sources=tuple(resolved_identities.items()),
        slot_file_sources=tuple(slot_identities.items()),
        resolved_required_dirs=frozenset(resolved_required_dirs),
        pinned_dirs=tuple(val_ctx.pinned_dirs.items()),
        allowed_symlink_dirs=frozenset(val_ctx.allowed_symlink_dirs),
        stats=stats,
    )


def stage_filelist_freeze(
    plan: FrozenFilelistPlan,
    stage_root: Path,
    logger=None,
    *,
    staged_by_source: Mapping[tuple[int, int], Path] | None = None,
) -> tuple[list[tuple[Path, Path]], list[Path]]:
    """Stage every file from *plan* inside *stage_root*; return ``(staged_files, extra_dirs)``."""
    staged_files: list[tuple[Path, Path]] = []
    stage_index = 0

    for real_abs, rel_path, src_path, src_id in plan.planned_sources:
        dest = plan.origin_dir / rel_path
        override = staged_by_source.get(src_id) if staged_by_source else None
        if override is not None:
            staged_files.append((override, dest))
            plan.stats["copied"] += 1
            continue
        staged = stage_root / f"stage_{stage_index}"
        stage_index += 1
        try:
            shutil.copy2(real_abs, staged)
            ensure_path_user_rw(staged)
        except OSError as e:
            if logger:
                logger.error(f"Error copying {src_path}: {e}")
            raise
        staged_files.append((staged, dest))
        plan.stats["copied"] += 1

    for src_real, rel_from_filelist, context, src_id in plan.planned_incdir_files:
        dest = plan.origin_dir / rel_from_filelist
        override = staged_by_source.get(src_id) if staged_by_source else None
        if override is not None:
            staged_files.append((override, dest))
            plan.stats["incdir_copied"] += 1
            continue
        staged = stage_root / f"stage_{stage_index}"
        stage_index += 1
        try:
            shutil.copy2(src_real, staged)
            ensure_path_user_rw(staged)
        except OSError as e:
            if logger:
                logger.error(f"Error copying {context}: {e}")
            raise
        staged_files.append((staged, dest))
        plan.stats["incdir_copied"] += 1

    staged_filelist = stage_root / f"stage_{stage_index}"
    staged_filelist.write_bytes(plan.rendered_filelist.encode("utf-8"))
    os.chmod(staged_filelist, ensure_user_rw_mode(plan.filelist_mode))
    staged_files.append((staged_filelist, plan.new_filelist))

    extra_dirs = [plan.origin_dir / rel_dir for rel_dir in plan.planned_dirs]
    return staged_files, extra_dirs


def log_filelist_freeze_summary(plan: FrozenFilelistPlan, logger) -> None:
    if logger:
        stats = plan.stats
        logger.info(
            f"Copied filelist and sources: "
            f"{stats['copied']} files from filelist, "
            f"{stats['incdir_copied']} files from +incdir, "
            f"{stats['missing']} missing, "
            f"{stats['incdir_skipped']} duplicates skipped"
        )


def copy_filelist_with_sources(
    input_filelist: str,
    workspace_dir: str,
    logger=None,
    *,
    filelist_plan: MaterializedFilelist | None = None,
) -> str:
    """Copy a filelist and all referenced sources/incdirs into ``workspace_dir/origin/``."""
    plan = prepare_filelist_freeze(
        input_filelist, workspace_dir, logger=logger, filelist_plan=filelist_plan
    )
    with tempfile.TemporaryDirectory(prefix="ecc-freeze-stage-") as stage_dir:
        staged_files, extra_dirs = stage_filelist_freeze(plan, Path(stage_dir), logger=logger)
        try:
            publish_staged_files(
                plan.origin_dir,
                staged_files,
                extra_dirs=extra_dirs,
                anchor=plan.walk_anchor,
                pinned_dirs=dict(plan.pinned_dirs),
                allowed_symlink_dirs=plan.allowed_symlink_dirs,
            )
        except Exception as e:
            if logger:
                logger.error(f"Failed to publish frozen filelist into {plan.origin_dir}: {e}")
            raise

    log_filelist_freeze_summary(plan, logger)
    return str(plan.new_filelist)


def _render_frozen_filelist(
    raw_text: str,
    rewritten_sources: dict[str, str],
    rewritten_incdirs: dict[str, str],
    logger=None,
) -> str:
    """Render and validate the frozen filelist text before writing anything to origin/."""
    lines = raw_text.splitlines(keepends=True)

    rewritten = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("+incdir+"):
            line = rewrite_incdir_line(line, rewritten_incdirs.get)
        else:
            line = rewrite_source_line(line, rewritten_sources.get)
        rewritten.append(line)

    if logger and (rewritten_sources or rewritten_incdirs):
        logger.info(
            f"Rewrote {len(rewritten_sources)} external source entries "
            f"and {len(rewritten_incdirs)} include dirs to frozen sources"
        )
    return "".join(rewritten)
