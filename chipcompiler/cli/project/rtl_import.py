"""Import external RTL sources into a manifest project."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.project.manifest import CONFIG_FILENAME, MANIFEST_FILENAME
from chipcompiler.project.manifest_write import manifest_lock, update_manifest_locked
from chipcompiler.utility.file import write_text_atomic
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
    with manifest_lock(root):
        return _import_project_rtl_locked(root, filelist=filelist, verilog=verilog, force=force)


def _import_project_rtl_locked(
    root: Path, *, filelist: str | None, verilog: tuple[str, ...], force: bool
) -> dict:
    rtl_root = root / "rtl"
    rtl_root.mkdir(exist_ok=True)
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

    ensure_targets_available(copied, force=force)
    for source, target in copied:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    if filelist:
        assert source_list is not None
        _write_filelist(copied[0][1], source_list, sources, include_dirs)

    register_rtl_locked(
        root,
        {"rtl": rtl_config},
        rtl_entries,
        origin_filelist=rtl_config[0] if filelist else None,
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


def register_rtl_locked(
    root: Path,
    design: dict[str, object],
    rtl_entries: list[str],
    *,
    origin_filelist: str | None,
    flow: dict[str, bool | None] | None = None,
    handoff_timing: dict[str, object] | None = None,
) -> None:
    """Register the RTL while the caller holds the project manifest lock."""
    config_path = root / CONFIG_FILENAME
    original = config_path.read_text(encoding="utf-8")
    text = original
    for table, values in (("design", design), ("flow", flow or {})):
        for name, value in values.items():
            if value is None:
                text = remove_scoped_key(text, table, name) or text
            else:
                text = set_scoped_key(text, table, name, value)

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

    if text != original:
        write_text_atomic(config_path, text)
    if not update_manifest_locked(root, mutate):
        if text != original:
            write_text_atomic(config_path, original)
        raise RtlImportError("rtl_registration_failed", "could not update project.json", str(root))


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


def ensure_targets_available(copied: list[tuple[Path, Path]], *, force: bool) -> None:
    targets = set()
    for _source, target in copied:
        if target in targets:
            raise RtlImportError(
                "rtl_target_collision", "multiple inputs map to the same target", str(target)
            )
        targets.add(target)
        if target.exists() and not force:
            raise RtlImportError(
                "rtl_target_exists", "target exists; use --force to replace it", str(target)
            )
    # A file cannot be written where another input needs a directory: a listed
    # source named like an include directory would stop the copy half-way.
    for target in sorted(targets):
        if any(parent in targets for parent in target.parents):
            raise RtlImportError(
                "rtl_target_collision", "one input maps into the target of another", str(target)
            )


def _write_filelist(
    target: Path,
    source_list: Path,
    sources: list[tuple[Path, Path]],
    include_dirs: dict[Path, Path],
) -> None:
    original = source_list.read_text(encoding="utf-8")
    replacements = {
        str(source): os.path.relpath(target_path, target.parent) for source, target_path in sources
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
                local = os.path.relpath(include_target, target.parent)
                if local != os.path.normpath(entry):
                    line = f"{prefix}+incdir+{rest.replace(entry, local, 1)}"
        elif stripped and not stripped.startswith(("#", "//", "+", "-")):
            resolved = (source_list.parent / stripped).resolve()
            if str(resolved) in replacements:
                line = replacements[str(resolved)]
        lines.append(line)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
