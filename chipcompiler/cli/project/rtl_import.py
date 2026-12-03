"""Import external RTL sources into a manifest project."""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path

from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.project.manifest import CONFIG_FILENAME, MANIFEST_FILENAME
from chipcompiler.project.manifest_write import (
    MANIFEST_LOCK_FILENAME,
    manifest_lock,
    update_manifest_locked,
)
from chipcompiler.utility.file import write_bytes_atomic, write_text_atomic
from chipcompiler.utility.filelist import (
    _remove_inline_comment,
    disambiguate_name,
    parse_filelist,
    parse_incdir_directives,
)


class RtlImportError(RuntimeError):
    def __init__(self, code: str, message: str, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


def import_project_rtl(
    project_dir: str,
    *,
    filelist: str | None = None,
    verilog: tuple[str, ...] = (),
    force: bool = False,
) -> dict:
    root = project_root(project_dir)
    if filelist and verilog:
        raise RtlImportError("rtl_inputs_exclusive", "use --filelist or --verilog, not both")
    rtl_root = root / "rtl"
    copied: list[tuple[Path, Path]] = []
    sources: list[tuple[Path, Path]] = []
    include_dirs: dict[Path, Path] = {}
    source_list: Path | None = None
    if filelist:
        source_list = Path(filelist).expanduser().resolve()
        if not source_list.is_file():
            raise RtlImportError("filelist_not_found", "filelist was not found", str(source_list))
        try:
            entries = parse_filelist(str(source_list))
        except (OSError, ValueError) as exc:
            raise RtlImportError("filelist_invalid", str(exc), str(source_list)) from exc
        if not entries:
            raise RtlImportError(
                "filelist_empty", "filelist contains no source files", str(source_list)
            )
        list_target = _target_for(source_list, source_list.parent, rtl_root)
        copied.append((source_list, list_target))
        sources = _filelist_sources(entries, source_list, rtl_root, list_target)
        copied.extend(sources)
        rtl_entries = [str(path.relative_to(root)) for _, path in sources]
        rtl_config = [str(list_target.relative_to(root))]
        source_rels = {path.relative_to(rtl_root).as_posix() for _, path in copied}
        include_dirs = _include_directories(source_list, rtl_root, taken_paths=source_rels)
        copied.extend(_include_files(include_dirs, root, rtl_root, copied))
    else:
        if not verilog:
            raise RtlImportError("rtl_inputs_missing", "no RTL input was provided")
        for item in verilog:
            source = Path(item).expanduser().resolve()
            if not source.is_file():
                raise RtlImportError(
                    "rtl_source_not_found", "Verilog source was not found", str(source)
                )
            copied.append((source, _target_for(source, source.parent, rtl_root)))
        rtl_entries = [str(path.relative_to(root)) for _, path in copied]
        rtl_config = rtl_entries

    ensure_targets_available(
        copied, force=force, directories=tuple(include_dirs.values()), project_root=root
    )
    design_updates: dict[str, object] = {"rtl": rtl_config}
    prepare_rtl_config(root, design_updates)
    with tempfile.TemporaryDirectory(prefix="ecc-rtl-stage-") as stage_dir:
        stage_root = Path(stage_dir)
        staged_files: list[tuple[Path, Path]] = []
        for index, (source, target) in enumerate(copied):
            staged = stage_root / f"stage_{index}"
            if filelist and index == 0:
                assert source_list is not None
                _write_filelist(
                    staged,
                    source_list,
                    sources,
                    include_dirs,
                    target_parent=target.parent,
                )
                shutil.copymode(source_list, staged)
            else:
                shutil.copy2(source, staged)
            staged_files.append((staged, target))

        register_rtl(
            root,
            design_updates,
            rtl_entries,
            origin_filelist=rtl_config[0] if filelist else None,
            staged_files=staged_files,
            extra_dirs=tuple(include_dirs.values()),
            force=force,
        )
    return {
        "project": str(root),
        "status": "rtl_imported",
        "filelist": rtl_config[0] if filelist else None,
        "rtl": rtl_entries,
        "include_dirs": [str(path.relative_to(root)) for path in include_dirs.values()] or None,
    }


#: ``[design]`` keys of ``ecc.toml`` that ``project.json`` keeps under another name.
_BASE_DESIGN_KEYS = {
    "top": "top_module",
    "clock_port": "clock",
    "frequency_mhz": "frequency_mhz",
    "sdc": "sdc",
}
HANDOFF_TIMING_KEY = "fe_handoff_timing"


def project_root(project_dir: str) -> Path:
    """The project directory, refused when it is not a manifest project."""
    root = Path(project_dir).resolve()
    config_path = root / CONFIG_FILENAME
    if not config_path.is_file():
        raise RtlImportError("missing_config", "ecc.toml was not found", str(config_path))
    if not (root / MANIFEST_FILENAME).is_file():
        raise RtlImportError("missing_manifest", "project.json was not found", str(root))
    return root


def _apply_rtl_config_updates(
    text: str,
    design: dict[str, object],
    flow: dict[str, bool | None] | None = None,
) -> str:
    updated = text
    for table, values in (("design", design), ("flow", flow or {})):
        for name, value in values.items():
            if value is None:
                updated = remove_scoped_key(updated, table, name) or updated
            else:
                updated = set_scoped_key(updated, table, name, value)
    return updated


def prepare_rtl_config_locked(
    root: Path,
    design: dict[str, object],
    *,
    flow: dict[str, bool | None] | None = None,
) -> str:
    """Compute updated ``ecc.toml`` text while the caller holds the project manifest lock."""
    config_path = root / CONFIG_FILENAME
    try:
        text = config_path.read_bytes().decode("utf-8")
        return _apply_rtl_config_updates(text, design, flow)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RtlImportError("config_error", str(exc), str(config_path)) from exc


def prepare_rtl_config(
    root: Path,
    design: dict[str, object],
    *,
    flow: dict[str, bool | None] | None = None,
) -> str:
    """Validate lock access and compute updated ``ecc.toml`` text before copying RTL files."""
    try:
        with manifest_lock(root):
            return prepare_rtl_config_locked(root, design, flow=flow)
    except OSError as exc:
        raise RtlImportError("manifest_lock_failed", str(exc), str(root)) from exc


def _missing_directories(
    root: Path,
    staged_files: Sequence[tuple[Path, Path]],
    extra_dirs: Sequence[Path],
) -> list[Path]:
    created_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def record_missing(directory: Path) -> None:
        chain: list[Path] = []
        cursor = directory
        while cursor != root and not cursor.exists() and cursor not in seen_dirs:
            chain.append(cursor)
            seen_dirs.add(cursor)
            cursor = cursor.parent
        created_dirs.extend(reversed(chain))

    for _staged, dest in staged_files:
        record_missing(dest.parent)
    for directory in extra_dirs:
        record_missing(directory)
    return created_dirs


def _rollback_published(
    published: list[tuple[Path, Path | None]], created_dirs: list[Path]
) -> list[str]:
    problems: list[str] = []
    for dest, backup in reversed(published):
        try:
            if backup is None:
                dest.unlink(missing_ok=True)
            else:
                os.replace(backup, dest)
        except OSError as exc:
            problems.append(f"{dest}: {exc}")
    for directory in reversed(created_dirs):
        with contextlib.suppress(OSError):
            directory.rmdir()
    return problems


def _create_rollback_backup(dest: Path) -> Path:
    """Create a sibling rollback backup of *dest* without removing the live pathname."""
    candidate = dest.parent / f".ecc-rtl-bak-{uuid.uuid4().hex}"
    try:
        os.link(dest, candidate)
        return candidate
    except OSError:
        pass
    fd, fallback_name = tempfile.mkstemp(prefix=".ecc-rtl-bak-", dir=dest.parent)
    os.close(fd)
    fallback = Path(fallback_name)
    try:
        shutil.copy2(dest, fallback)
    except BaseException:
        fallback.unlink(missing_ok=True)
        raise
    return fallback


def _publish_file(
    staged_src: Path, dest: Path, *, preserve_existing_mode: bool = False
) -> Path | None:
    """Publish *staged_src* at *dest* atomically; return backup path if replaced."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ecc-rtl-new-", dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    backup: Path | None = None
    replaced_dest = False
    try:
        if preserve_existing_mode and dest.exists() and not dest.is_dir():
            shutil.copyfile(staged_src, tmp_path)
            shutil.copymode(dest, tmp_path)
        else:
            shutil.copy2(staged_src, tmp_path)
        if dest.exists():
            if dest.is_dir():
                raise OSError(f"import target is a directory: {dest}")
            backup = _create_rollback_backup(dest)
        os.replace(tmp_path, dest)
        replaced_dest = True
    finally:
        if not replaced_dest:
            tmp_path.unlink(missing_ok=True)
            if backup is not None:
                backup.unlink(missing_ok=True)
    return backup


def register_rtl_locked(
    root: Path,
    design: dict[str, object],
    rtl_entries: list[str],
    *,
    origin_filelist: str | None,
    flow: dict[str, bool | None] | None = None,
    handoff_timing: dict[str, object] | None = None,
    staged_files: Sequence[tuple[Path, Path]] = (),
    extra_dirs: Sequence[Path] = (),
    preserve_mode_targets: Sequence[Path] = (),
    force: bool = False,
) -> None:
    """Publish staged RTL files and update ``ecc.toml`` + ``project.json`` while locked."""
    config_path = root / CONFIG_FILENAME
    preserve_modes = {path.resolve() for path in preserve_mode_targets}

    def mutate(document: dict) -> None:
        base = document.setdefault("base_design", {})
        base["rtl_list"] = rtl_entries
        for name, key in _BASE_DESIGN_KEYS.items():
            if name in design and design[name] is None:
                base.pop(key, None)
            elif name in design:
                base[key] = design[name]
        base["origin_verilog"] = rtl_entries[0] if rtl_entries else ""
        if origin_filelist:
            base["origin_filelist"] = origin_filelist
        document["design_name"] = document.get("design_name") or root.name
        if handoff_timing:
            document[HANDOFF_TIMING_KEY] = handoff_timing
        elif handoff_timing is not None:
            document.pop(HANDOFF_TIMING_KEY, None)

    if staged_files or extra_dirs:
        ensure_targets_available(
            staged_files,
            force=force,
            directories=extra_dirs,
            project_root=root,
        )
    try:
        original_bytes = config_path.read_bytes()
        original = original_bytes.decode("utf-8")
        updated = _apply_rtl_config_updates(original, design, flow)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RtlImportError("config_error", str(exc), str(config_path)) from exc
    created_dirs = _missing_directories(root, staged_files, extra_dirs)
    published: list[tuple[Path, Path | None]] = []
    config_written = False
    manifest_phase = False
    try:
        for directory in extra_dirs:
            directory.mkdir(parents=True, exist_ok=True)
        for staged_src, dest in staged_files:
            published.append(
                (
                    dest,
                    _publish_file(
                        staged_src,
                        dest,
                        preserve_existing_mode=dest.resolve() in preserve_modes,
                    ),
                )
            )
        if updated != original:
            write_text_atomic(str(config_path), updated)
            config_written = True
        manifest_phase = True
        if not update_manifest_locked(root, mutate):
            raise OSError("Project Manifest update failed")
    except BaseException as exc:
        rollback_problems = _rollback_published(published, created_dirs)
        if config_written:
            try:
                write_bytes_atomic(config_path, original_bytes)
            except OSError as rollback_error:
                rollback_problems.append(f"{config_path}: {rollback_error}")
        if rollback_problems:
            raise RtlImportError(
                "config_error",
                f"{exc}; rollback failed: {'; '.join(rollback_problems)}",
                str(config_path),
            ) from exc
        if isinstance(exc, RtlImportError):
            raise
        code = "manifest_update_failed" if manifest_phase else "rtl_copy_failed"
        raise RtlImportError(code, str(exc), str(root)) from exc
    for _dest, backup in published:
        if backup is not None:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)


def register_rtl(
    root: Path,
    design: dict[str, object],
    rtl_entries: list[str],
    *,
    origin_filelist: str | None,
    flow: dict[str, bool | None] | None = None,
    handoff_timing: dict[str, object] | None = None,
    staged_files: Sequence[tuple[Path, Path]] = (),
    extra_dirs: Sequence[Path] = (),
    preserve_mode_targets: Sequence[Path] = (),
    force: bool = False,
) -> None:
    """Publish staged RTL files and update ``ecc.toml`` + ``project.json`` under one lock."""
    try:
        with manifest_lock(root):
            register_rtl_locked(
                root,
                design,
                rtl_entries,
                origin_filelist=origin_filelist,
                flow=flow,
                handoff_timing=handoff_timing,
                staged_files=staged_files,
                extra_dirs=extra_dirs,
                preserve_mode_targets=preserve_mode_targets,
                force=force,
            )
    except OSError as exc:
        raise RtlImportError("manifest_lock_failed", str(exc), str(root)) from exc


def _target_for(source: Path, base: Path, rtl_root: Path) -> Path:
    try:
        relative = source.relative_to(base)
    except ValueError:
        relative = Path(source.name)
    return contained_target(rtl_root / relative, rtl_root, source)


def contained_target(target: Path, root: Path, source: Path) -> Path:
    """Resolve *target*, refusing links outside its allowed project destination.

    RTL imports pass the project's ``rtl/``; timing inputs pass the project root.
    """
    target = target.resolve()
    if target != root and root not in target.parents:
        raise RtlImportError(
            "rtl_path_escape", "import target escapes its project destination", str(source)
        )
    return target


def _reserve_path(taken: set[str], rel: str) -> None:
    if rel and rel != ".":
        taken.add(rel)
        taken.add(rel.split("/", 1)[0])


def _filelist_sources(
    entries: list[str], source_list: Path, rtl_root: Path, list_target: Path
) -> list[tuple[Path, Path]]:
    """Map filelist sources below ``rtl/``, disambiguating colliding external basenames."""
    resolved: list[tuple[Path, bool]] = []
    for entry in entries:
        source = (source_list.parent / entry).resolve()
        if not source.is_file():
            raise RtlImportError(
                "rtl_source_not_found", "filelist source was not found", str(source)
            )
        resolved.append((source, source.is_relative_to(source_list.parent)))

    assigned: dict[Path, Path] = {}
    taken: set[str] = set()
    _reserve_path(taken, list_target.relative_to(rtl_root).as_posix())
    for source, in_tree in resolved:
        if in_tree and source not in assigned:
            target = _target_for(source, source_list.parent, rtl_root)
            assigned[source] = target
            _reserve_path(taken, target.relative_to(rtl_root).as_posix())

    sources: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for source, in_tree in resolved:
        if source in seen:
            continue
        seen.add(source)
        if in_tree:
            sources.append((source, assigned[source]))
            continue
        try:
            rel_name = disambiguate_name(source.name, str(source), taken, kind="sources")
        except ValueError as exc:
            raise RtlImportError(
                "rtl_target_collision", str(exc), str(rtl_root / source.name)
            ) from exc
        taken.add(rel_name)
        target = contained_target(rtl_root / rel_name, rtl_root, source)
        assigned[source] = target
        sources.append((source, target))
    return sources


def _include_directories(
    source_list: Path, rtl_root: Path, *, taken_paths: set[str] | None = None
) -> dict[Path, Path]:
    """Map each ``+incdir+`` directory of the filelist to its place below ``rtl/``.

    A directory below the filelist's own directory keeps its relative path;
    external directories sharing a basename are disambiguated with their parent
    directory name rather than colliding under ``rtl/``.
    """
    resolved_dirs: list[tuple[Path, bool]] = []
    seen_dirs: set[Path] = set()
    for entry in parse_incdir_directives(str(source_list)):
        source_dir = (source_list.parent / entry).resolve()
        if source_dir in seen_dirs:
            continue
        seen_dirs.add(source_dir)
        if not source_dir.is_dir():
            raise RtlImportError(
                "rtl_incdir_not_found", "filelist include directory was not found", str(source_dir)
            )
        resolved_dirs.append((source_dir, source_dir.is_relative_to(source_list.parent)))

    targets: dict[Path, Path] = {}
    taken: set[str] = set()
    for rel in taken_paths or ():
        _reserve_path(taken, rel)

    for source_dir, in_tree in resolved_dirs:
        if in_tree:
            target = _target_for(source_dir, source_list.parent, rtl_root)
            targets[source_dir] = target
            _reserve_path(taken, target.relative_to(rtl_root).as_posix())

    for source_dir, in_tree in resolved_dirs:
        if in_tree:
            continue
        base_name = source_dir.name or "include"
        try:
            anchor = disambiguate_name(
                base_name, str(source_dir), taken, kind="include directories"
            )
        except ValueError as exc:
            raise RtlImportError(
                "rtl_target_collision", str(exc), str(rtl_root / base_name)
            ) from exc
        taken.add(anchor)
        targets[source_dir] = contained_target(rtl_root / anchor, rtl_root, source_dir)
    return targets


def _include_files(
    include_dirs: dict[Path, Path],
    project_root: Path,
    rtl_root: Path,
    copied: list[tuple[Path, Path]],
) -> list[tuple[Path, Path]]:
    """The files below the include directories that still have to be copied.

    Every file is taken, as workspace creation does for a filelist: an
    ``include`` may name a path below the directory. Files the filelist
    already lists, the project itself when it lies inside an include
    directory, and ``rtl/`` - the output of an earlier import, when the
    include directory is the project root - are left out. Each destination is
    checked like the target of a listed source: it has to stay below ``rtl/``.

    A directory link inside an include directory is followed, so a header
    included through the link is there after the import. A directory the
    walk has already entered on the way down is not entered again, however
    it is reached, so links that point at each other cannot make it loop.
    """
    known = set(copied)
    files: list[tuple[Path, Path]] = []
    for source_dir, target_dir in include_dirs.items():
        # The real directories entered on the way to each walked path.
        ancestry: dict[str, frozenset[Path]] = {
            str(source_dir): frozenset({Path(source_dir).resolve()})
        }
        for current, directories, names in os.walk(source_dir, followlinks=True):
            entered = ancestry.pop(current, frozenset({Path(current).resolve()}))
            kept = []
            for name in sorted(directories):
                resolved = (Path(current) / name).resolve()
                if resolved in (project_root, rtl_root) or resolved in entered:
                    continue
                kept.append(name)
                ancestry[os.path.join(current, name)] = entered | {resolved}
            directories[:] = kept
            for name in sorted(names):
                source = Path(current) / name
                target = contained_target(
                    target_dir / source.relative_to(source_dir), rtl_root, source
                )
                pair = (source, target)
                if pair in known or source.resolve() == pair[1]:
                    continue
                known.add(pair)
                files.append(pair)
    return files


_PROTECTED_PROJECT_FILES = (CONFIG_FILENAME, MANIFEST_FILENAME, MANIFEST_LOCK_FILENAME)


def _protected_project_paths(root: Path) -> tuple[Path, ...]:
    resolved_root = root.resolve()
    return tuple((resolved_root / name).resolve() for name in _PROTECTED_PROJECT_FILES)


def _aliases_protected(path: Path, protected: Sequence[Path]) -> bool:
    resolved = path.resolve()
    if resolved in protected:
        return True
    if not resolved.exists():
        return False
    return any(item.exists() and os.path.samefile(resolved, item) for item in protected)


def ensure_targets_available(
    copied: Sequence[tuple[Path, Path]],
    *,
    force: bool,
    directories: Sequence[Path] = (),
    project_root: Path | None = None,
) -> None:
    resolved_root = project_root.resolve() if project_root is not None else None
    protected = _protected_project_paths(resolved_root) if resolved_root is not None else ()
    targets = set()
    for source, target in copied:
        checked = target
        if resolved_root is not None:
            checked = contained_target(target, resolved_root, source)
            if _aliases_protected(checked, protected):
                raise RtlImportError(
                    "rtl_path_escape",
                    "import target aliases a protected project file",
                    str(target),
                )
        if checked in targets:
            raise RtlImportError(
                "rtl_target_collision", "multiple inputs map to the same target", str(checked)
            )
        targets.add(checked)
        if checked.is_dir():
            raise RtlImportError(
                "rtl_target_collision", "target exists as a directory", str(checked)
            )
        if checked.exists() and not force:
            raise RtlImportError(
                "rtl_target_exists", "target exists; use --force to replace it", str(checked)
            )
    # A file cannot be written where another input needs a directory: a listed
    # source named like an include directory would stop the copy half-way.
    for target in sorted(targets):
        if any(parent in targets for parent in target.parents):
            raise RtlImportError(
                "rtl_target_collision", "one input maps into the target of another", str(target)
            )
    for directory in directories:
        checked_dir = directory
        if resolved_root is not None:
            checked_dir = contained_target(directory, resolved_root, directory)
            if _aliases_protected(checked_dir, protected):
                raise RtlImportError(
                    "rtl_path_escape",
                    "include directory aliases a protected project file",
                    str(directory),
                )
        if checked_dir in targets or any(parent in targets for parent in checked_dir.parents):
            raise RtlImportError(
                "rtl_target_collision",
                "include directory collides with an import file target",
                str(checked_dir),
            )
        if checked_dir.exists() and not checked_dir.is_dir():
            raise RtlImportError(
                "rtl_target_collision",
                "include directory collides with an existing file",
                str(checked_dir),
            )


def _write_filelist(
    target: Path,
    source_list: Path,
    sources: list[tuple[Path, Path]],
    include_dirs: dict[Path, Path],
    *,
    target_parent: Path | None = None,
) -> None:
    rel_base = target.parent if target_parent is None else target_parent
    original = source_list.read_text(encoding="utf-8")
    replacements = {
        str(source): os.path.relpath(target_path, rel_base) for source, target_path in sources
    }
    lines = []
    for line in original.splitlines():
        stripped = line.strip().strip("\"'")
        if line.strip().startswith("+incdir+"):
            # Only the path is replaced, and only when it changes: quoting and
            # an inline comment stay as written.
            prefix, _, rest = line.partition("+incdir+")
            entry = _remove_inline_comment(rest).strip().strip("\"'")
            include_target = include_dirs.get((source_list.parent / entry).resolve())
            if entry and include_target is not None:
                local = os.path.relpath(include_target, rel_base)
                if local != os.path.normpath(entry):
                    line = f"{prefix}+incdir+{rest.replace(entry, local, 1)}"
        elif stripped and not stripped.startswith(("#", "//", "+", "-")):
            resolved = (source_list.parent / stripped).resolve()
            if str(resolved) in replacements:
                line = replacements[str(resolved)]
        lines.append(line)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
