"""Import external RTL sources into a manifest project."""

import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.cli.project.rtl_import.targets import (
    RtlImportError,
    contained_target,
    ensure_targets_available,
    filelist_targets,
    resolve_target_in_root,
)
from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.project.manifest_write import (
    manifest_lock,
    update_manifest_locked,
)
from chipcompiler.project.records.import_journal import (
    IMPORT_JOURNAL_FILENAME,
    journal_exists_in_dir,
    remove_import_journal,
    write_import_journal,
)
from chipcompiler.project.records.manifest import CONFIG_FILENAME, MANIFEST_FILENAME
from chipcompiler.utility.file import (
    PinnedDirectoryCache,
    PublishedEntry,
    cleanup_published_backups,
    default_file_mode,
    ensure_path_user_rw,
    ensure_user_rw_mode,
    read_text_and_mode,
    rollback_published,
)
from chipcompiler.utility.filelist import (
    extract_source_entry,
    needs_filelist_path_rewrite,
    parse_filelist_content,
    parse_incdir_content,
    rewrite_incdir_line,
    rewrite_source_line,
    walk_include_tree,
)

__all__ = [
    "HANDOFF_TIMING_KEY",
    "LockedRegistrationPlan",
    "PinnedProjectImport",
    "RtlImportError",
    "contained_target",
    "ensure_targets_available",
    "import_project_rtl",
    "pinned_project_import",
    "prepare_rtl_config",
    "project_root",
    "register_rtl",
    "resolve_target_in_root",
]


@dataclass(frozen=True)
class LockedRegistrationPlan:
    """Overrides computed under ``manifest_lock`` right before journaled publication."""

    design: dict[str, object]
    flow: dict[str, bool | None] = field(default_factory=dict)
    handoff_timing: dict[str, object] | None = None
    managed_files: Sequence[tuple[Path, Path]] = ()


@dataclass(frozen=True)
class PinnedProjectImport:
    """Single pinned project-root lifetime shared across preflight, staging, and publication."""

    root: Path
    dir_cache: PinnedDirectoryCache
    root_fd: int

    def prepare_config(
        self, design: dict[str, object], *, flow: dict[str, bool | None] | None = None
    ) -> str:
        return prepare_rtl_config(self.root, design, flow=flow, root_fd=self.root_fd)

    def ensure_targets(
        self,
        pairs: Sequence[tuple[Path, Path]],
        *,
        force: bool,
        directories: Sequence[Path] = (),
    ) -> None:
        ensure_targets_available(
            pairs,
            force=force,
            directories=directories,
            project_root=self.root,
            root_fd=self.root_fd,
        )

    def register(
        self,
        design: dict[str, object],
        rtl_entries: list[str],
        *,
        origin_filelist: str | None,
        flow: dict[str, bool | None] | None = None,
        handoff_timing: dict[str, object] | None = None,
        staged_files: Sequence[tuple[Path, Path]] = (),
        extra_dirs: Sequence[Path] = (),
        preserve_mode_targets: Sequence[Path] = (),
        prepare_locked: Callable[[int, Path], LockedRegistrationPlan] | None = None,
        force: bool = False,
    ) -> None:
        register_rtl(
            self.root,
            design,
            rtl_entries,
            origin_filelist=origin_filelist,
            flow=flow,
            handoff_timing=handoff_timing,
            staged_files=staged_files,
            extra_dirs=extra_dirs,
            preserve_mode_targets=preserve_mode_targets,
            force=force,
            dir_cache=self.dir_cache,
            prepare_locked=prepare_locked,
        )


@contextlib.contextmanager
def pinned_project_import(root: Path) -> Iterator[PinnedProjectImport]:
    """Open and pin *root* once so every phase of a project import targets the same directory."""
    with PinnedDirectoryCache(root) as dir_cache:
        try:
            root_fd = dir_cache.ensure_root()
        except OSError as exc:
            raise RtlImportError("manifest_lock_failed", str(exc), str(root)) from exc
        yield PinnedProjectImport(root=root, dir_cache=dir_cache, root_fd=root_fd)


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
    source_mappings: dict[str, Path] = {}
    include_pairs: list[tuple[Path, Path]] = []
    incdir_mappings: dict[str, Path] = {}
    source_list: Path | None = None
    raw_filelist = ""
    filelist_mode = default_file_mode()
    if filelist:
        source_list = Path(filelist).expanduser().resolve()
        if not source_list.is_file():
            raise RtlImportError("filelist_not_found", "filelist was not found", str(source_list))
        try:
            raw_filelist, raw_mode = read_text_and_mode(source_list)
            filelist_mode = ensure_user_rw_mode(raw_mode)
            entries = parse_filelist_content(raw_filelist)
        except (OSError, ValueError) as exc:
            raise RtlImportError("filelist_invalid", str(exc), str(source_list)) from exc
        if not entries:
            raise RtlImportError(
                "filelist_empty", "filelist contains no source files", str(source_list)
            )
        list_target = _target_for(source_list, source_list.parent, rtl_root)
        copied.append((source_list, list_target))
        sources = filelist_targets(
            entries, source_list.parent, rtl_root, reserved=(list_target,), directories=False
        )
        source_pairs = list(dict.fromkeys(sources.values()))
        copied.extend(source_pairs)
        source_mappings = {entry: target for entry, (_, target) in sources.items()}
        rtl_entries = [str(path.relative_to(root)) for _, path in source_pairs]
        rtl_config = [str(list_target.relative_to(root))]
        incdirs = filelist_targets(
            parse_incdir_content(raw_filelist),
            source_list.parent,
            rtl_root,
            reserved=[target for _, target in copied],
            directories=True,
        )
        include_pairs = list(dict.fromkeys(incdirs.values()))
        incdir_mappings = {entry: target for entry, (_, target) in incdirs.items()}
        copied.extend(_include_files(include_pairs, root, rtl_root, copied))
    else:
        if not verilog:
            raise RtlImportError("rtl_inputs_missing", "no RTL input was provided")
        seen_pairs: set[tuple[Path, Path]] = set()
        for item in verilog:
            source = Path(item).expanduser().resolve()
            if not source.is_file():
                raise RtlImportError(
                    "rtl_source_not_found", "Verilog source was not found", str(source)
                )
            pair = (source, _target_for(source, source.parent, rtl_root))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            copied.append(pair)
        rtl_entries = [str(path.relative_to(root)) for _, path in copied]
        rtl_config = rtl_entries

    include_targets = tuple(target for _src, target in include_pairs)
    design_updates: dict[str, object] = {"rtl": rtl_config}
    with pinned_project_import(root) as tx:
        tx.prepare_config(design_updates)
        tx.ensure_targets(copied, force=force, directories=include_targets)
        try:
            with tempfile.TemporaryDirectory(prefix="ecc-rtl-stage-") as stage_dir:
                stage_root = Path(stage_dir)
                staged_files: list[tuple[Path, Path]] = []
                for index, (source, target) in enumerate(copied):
                    staged = stage_root / f"stage_{index}"
                    if filelist and index == 0:
                        assert source_list is not None
                        try:
                            _write_filelist(
                                staged,
                                raw_filelist,
                                source_mappings,
                                incdir_mappings,
                                target_parent=target.parent,
                            )
                            os.chmod(staged, filelist_mode)
                        except ValueError as exc:
                            raise RtlImportError(
                                "filelist_invalid", str(exc), str(source_list)
                            ) from exc
                        except OSError as exc:
                            raise RtlImportError(
                                "rtl_copy_failed", str(exc), str(source_list)
                            ) from exc
                    else:
                        try:
                            shutil.copy2(source, staged)
                            ensure_path_user_rw(staged)
                        except OSError as exc:
                            raise RtlImportError("rtl_copy_failed", str(exc), str(source)) from exc
                    staged_files.append((staged, target))

                tx.register(
                    design_updates,
                    rtl_entries,
                    origin_filelist=rtl_config[0] if filelist else None,
                    staged_files=staged_files,
                    extra_dirs=include_targets,
                    force=force,
                )
        except OSError as exc:
            raise RtlImportError("rtl_copy_failed", str(exc), str(root)) from exc
    return {
        "project": str(root),
        "status": "rtl_imported",
        "filelist": rtl_config[0] if filelist else None,
        "rtl": rtl_entries,
        "include_dirs": [str(path.relative_to(root)) for path in include_targets] or None,
    }


#: ``[design]`` keys of ``ecc.toml`` that ``project.json`` keeps under another name.
_BASE_DESIGN_KEYS = {
    "top": "top_module",
    "clock_port": "clock",
    "frequency_mhz": "frequency_mhz",
    "sdc": "sdc",
}
HANDOFF_TIMING_KEY = "fe_handoff_timing"


def _apply_toml_updates(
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


def project_root(project_dir: str) -> Path:
    """The project directory, refused when it is not a manifest project."""
    root = Path(project_dir).resolve()
    config_path = root / CONFIG_FILENAME
    if not config_path.is_file():
        raise RtlImportError("missing_config", "ecc.toml was not found", str(config_path))
    if not (root / MANIFEST_FILENAME).is_file():
        raise RtlImportError("missing_manifest", "project.json was not found", str(root))
    return root


def prepare_rtl_config(
    root: Path,
    design: dict[str, object],
    *,
    flow: dict[str, bool | None] | None = None,
    root_fd: int | None = None,
) -> str:
    """Validate lock access and compute updated ``ecc.toml`` text before copying RTL files."""
    config_path = root / CONFIG_FILENAME
    try:
        with contextlib.ExitStack() as stack:
            if root_fd is None:
                cache = stack.enter_context(PinnedDirectoryCache(root))
                root_fd = cache.ensure_root()
            with manifest_lock(root, dir_fd=root_fd):
                try:
                    cfg_fd = os.open(CONFIG_FILENAME, os.O_RDONLY, dir_fd=root_fd)
                    with os.fdopen(cfg_fd, "rb") as cfg_handle:
                        text = cfg_handle.read().decode("utf-8")
                    text = _apply_toml_updates(text, design, flow)
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    raise RtlImportError("config_error", str(exc), str(config_path)) from exc
    except OSError as exc:
        raise RtlImportError("manifest_lock_failed", str(exc), str(root)) from exc
    return text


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
    dir_cache: PinnedDirectoryCache | None = None,
    prepare_locked: Callable[[int, Path], LockedRegistrationPlan] | None = None,
) -> None:
    """Publish staged RTL files and update ``ecc.toml`` + ``project.json`` under one lock."""
    config_path = root / CONFIG_FILENAME
    manifest_path = root / MANIFEST_FILENAME
    preserve_modes = {Path(os.path.abspath(path)) for path in preserve_mode_targets}

    effective_design: dict[str, object] = dict(design)
    effective_flow: dict[str, bool | None] = dict(flow or {})
    effective_handoff_timing: dict[str, object] | None = handoff_timing

    def mutate(document: dict) -> None:
        base = document.setdefault("base_design", {})
        base["rtl_list"] = rtl_entries
        for name, key in _BASE_DESIGN_KEYS.items():
            if name in effective_design and effective_design[name] is None:
                base.pop(key, None)
            elif name in effective_design:
                base[key] = effective_design[name]
        base["origin_verilog"] = rtl_entries[0] if rtl_entries else ""
        if origin_filelist:
            base["origin_filelist"] = origin_filelist
        document["design_name"] = document.get("design_name") or root.name
        if effective_handoff_timing:
            document[HANDOFF_TIMING_KEY] = effective_handoff_timing
        elif effective_handoff_timing is not None:
            document.pop(HANDOFF_TIMING_KEY, None)

    try:
        with contextlib.ExitStack() as stack:
            if dir_cache is None:
                dir_cache = stack.enter_context(PinnedDirectoryCache(root))
            root_fd = dir_cache.ensure_root()
            with manifest_lock(root, dir_fd=root_fd):
                if staged_files or extra_dirs:
                    ensure_targets_available(
                        staged_files,
                        force=force,
                        directories=extra_dirs,
                        project_root=root,
                        root_fd=root_fd,
                    )
                with tempfile.TemporaryDirectory(prefix="ecc-cfg-stage-") as cfg_stage_dir:
                    managed_files: tuple[tuple[Path, Path], ...] = ()
                    if prepare_locked is not None:
                        plan = prepare_locked(root_fd, Path(cfg_stage_dir))
                        effective_design = dict(plan.design)
                        effective_flow = dict(plan.flow)
                        effective_handoff_timing = plan.handoff_timing
                        managed_files = tuple(plan.managed_files)
                    try:
                        # Capture bytes and permissions from the exact same open descriptor
                        # so even a symlinked private ecc.toml preserves its referenced mode.
                        cfg_fd = os.open(CONFIG_FILENAME, os.O_RDONLY, dir_fd=root_fd)
                        with os.fdopen(cfg_fd, "rb") as cfg_handle:
                            config_mode = ensure_user_rw_mode(os.fstat(cfg_handle.fileno()).st_mode)
                            original = cfg_handle.read().decode("utf-8")
                        updated = _apply_toml_updates(original, effective_design, effective_flow)
                    except (OSError, UnicodeDecodeError, ValueError) as exc:
                        raise RtlImportError("config_error", str(exc), str(config_path)) from exc
                    staged_config = Path(cfg_stage_dir) / CONFIG_FILENAME
                    staged_config.write_bytes(updated.encode("utf-8"))
                    os.chmod(staged_config, config_mode)
                    published: list[PublishedEntry] = []
                    in_manifest_phase = False
                    journal_written = False
                    commit_attempted = False
                    affected_dir_fds: set[int] = {root_fd}
                    try:
                        for directory in extra_dirs:
                            dir_cache.ensure_dir(directory)
                        # Pre-create all rollback backups, sync backups + parent dirs, and
                        # persist/fsync the recovery journal BEFORE any live replacement.
                        for _staged_src, dest in staged_files:
                            dir_cache.journal_existing(dest, published=published)
                        for _staged_src, dest in managed_files:
                            dir_cache.journal_existing(dest, published=published)
                        dir_cache.journal_existing(config_path, published=published)
                        dir_cache.journal_existing(manifest_path, published=published)
                        affected_dir_fds = {
                            root_fd,
                            *(parent_fd for parent_fd, _ in dir_cache.created_dirs),
                            *(entry.parent_fd for entry in published),
                        }
                        dir_cache.fsync_dirs(affected_dir_fds)
                        journal_written = True
                        write_import_journal(root_fd, root, published, dir_cache.created_rel_dirs)
                        for staged_src, dest in staged_files:
                            dir_cache.publish_file(
                                staged_src,
                                dest,
                                published=published,
                                preserve_existing_mode=Path(os.path.abspath(dest))
                                in preserve_modes,
                                already_journaled=True,
                            )
                        for staged_src, dest in managed_files:
                            dir_cache.publish_file(
                                staged_src,
                                dest,
                                published=published,
                                preserve_existing_mode=True,
                                already_journaled=True,
                            )
                        dir_cache.publish_file(
                            staged_config,
                            config_path,
                            published=published,
                            already_journaled=True,
                        )
                        in_manifest_phase = True
                        if not update_manifest_locked(root, mutate, dir_fd=root_fd):
                            raise OSError("Project Manifest update failed")
                        # Sync all affected directories before removing the journal so
                        # every published file and project.json rename is durable at commit.
                        dir_cache.fsync_dirs(affected_dir_fds)
                        commit_attempted = True
                        remove_import_journal(root_fd, sync=False)
                        journal_written = False
                    except BaseException as exc:
                        # Decide commit vs rollback from the on-disk journal state under lock so
                        # an interrupt right after journal unlink never rolls back a commit.
                        if commit_attempted and not journal_exists_in_dir(root_fd):
                            try:
                                os.fsync(root_fd)
                            except OSError as sync_exc:
                                if isinstance(exc, Exception):
                                    raise RtlImportError(
                                        "manifest_update_failed",
                                        f"{exc}; commit fsync failed: {sync_exc}",
                                        str(root),
                                    ) from exc
                                raise
                            cleanup_published_backups(published)
                            if isinstance(exc, Exception):
                                raise RtlImportError(
                                    "manifest_update_failed", str(exc), str(root)
                                ) from exc
                            raise
                        rollback_problems = rollback_published(
                            published, dir_cache.created_dirs, sync=True
                        )
                        if not rollback_problems:
                            try:
                                dir_cache.fsync_dirs(affected_dir_fds)
                            except OSError as sync_exc:
                                rollback_problems.append(f"rollback fsync: {sync_exc}")
                        if journal_written and not rollback_problems:
                            try:
                                remove_import_journal(root_fd, sync=True)
                            except OSError as rm_exc:
                                rollback_problems.append(f"{IMPORT_JOURNAL_FILENAME}: {rm_exc}")
                        if not isinstance(exc, Exception):
                            raise
                        if rollback_problems:
                            code = (
                                "manifest_update_failed" if in_manifest_phase else "rtl_copy_failed"
                            )
                            raise RtlImportError(
                                code,
                                f"{exc}; rollback failed: {'; '.join(rollback_problems)}",
                                str(config_path if in_manifest_phase else root),
                            ) from exc
                        if isinstance(exc, RtlImportError):
                            raise
                        code = "manifest_update_failed" if in_manifest_phase else "rtl_copy_failed"
                        raise RtlImportError(code, str(exc), str(root)) from exc
                    try:
                        os.fsync(root_fd)
                    except OSError as exc:
                        raise RtlImportError("manifest_update_failed", str(exc), str(root)) from exc
                    cleanup_published_backups(published)
    except OSError as exc:
        raise RtlImportError("manifest_lock_failed", str(exc), str(root)) from exc


def _target_for(source: Path, base: Path, rtl_root: Path) -> Path:
    try:
        relative = source.relative_to(base)
    except ValueError:
        relative = Path(source.name)
    return contained_target(rtl_root / relative, rtl_root, source)


def _include_files(
    include_dirs: Sequence[tuple[Path, Path]],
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
    Directory walks are cached by resolved real path so distinct alias
    destinations targeting the same tree walk it at most once.
    """
    known = {(src.resolve(), dst) for src, dst in copied}
    walk_cache: dict[Path, list[tuple[Path, Path]]] = {}
    files: list[tuple[Path, Path]] = []
    for source_dir, target_dir in include_dirs:
        walked = walk_cache.get(source_dir)
        if walked is None:
            try:
                walked = walk_include_tree(source_dir, skip_dirs=(project_root, rtl_root))
            except OSError as exc:
                raise RtlImportError("rtl_copy_failed", str(exc), str(source_dir)) from exc
            walk_cache[source_dir] = walked
        for source, rel_path in walked:
            resolved_source = source.resolve()
            target = contained_target(target_dir / rel_path, rtl_root, source)
            key = (resolved_source, target)
            if key in known or resolved_source == target:
                continue
            known.add(key)
            files.append((source, target))
    return files


def _write_filelist(
    target: Path,
    raw_filelist: str,
    source_mappings: dict[str, Path],
    incdir_mappings: dict[str, Path],
    *,
    target_parent: Path | None = None,
) -> None:
    rel_base = target.parent if target_parent is None else target_parent
    replacements = {
        entry: os.path.relpath(target_path, rel_base)
        for entry, target_path in source_mappings.items()
    }

    def _rewrite_incdir(entry: str) -> str | None:
        include_target = incdir_mappings.get(entry)
        if include_target is None:
            return None
        local = os.path.relpath(include_target, rel_base)
        return local if needs_filelist_path_rewrite(entry, local) else None

    emitted_targets: set[str] = set()
    lines = []
    for line in raw_filelist.splitlines():
        stripped = line.strip()
        if stripped.startswith("+incdir+"):
            line = rewrite_incdir_line(line, _rewrite_incdir)
        elif (candidate := extract_source_entry(line)) is not None:
            mapped = replacements.get(candidate)
            if mapped is not None:
                if mapped in emitted_targets:
                    continue
                emitted_targets.add(mapped)
                line = rewrite_source_line(
                    line,
                    lambda entry, m=mapped: m if needs_filelist_path_rewrite(entry, m) else None,
                )
        lines.append(line)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
