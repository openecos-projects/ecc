"""Materialize multi-entry ``design.rtl`` declarations into one workspace freeze plan."""

import os
import shutil
import tempfile
from pathlib import Path

from chipcompiler.cli.project.config import FILELIST_SUFFIXES, _resolve_path
from chipcompiler.utility.filelist import (
    MaterializedFilelist,
    extract_source_entry,
    filelist_base_dir,
    format_filelist_path,
    parse_filelist_content,
    resolve_entry_path,
    resolve_real_path,
    rewrite_incdir_line,
    safe_relative_alias,
)


def _contained_in_tree_rel(
    raw_entry: str, base_dir: str, base_root: Path, resolved: Path
) -> str | None:
    """One contained-path calculation shared by sources and ``+incdir+`` directives."""
    if not resolved.is_relative_to(base_root):
        return None
    alias = safe_relative_alias(raw_entry, base_dir, resolved)
    if alias is not None:
        return alias
    named = Path(resolve_entry_path(raw_entry, base_dir))
    if named.is_relative_to(base_root):
        return str(named.relative_to(base_root))
    return str(resolved.relative_to(base_root))


def _register_dest(
    out_entry: str,
    rel_dest: str,
    resolved: Path,
    dest_map: dict[str, str],
    claimed: dict[str, tuple[int, int]],
) -> None:
    norm = os.path.normpath(rel_dest)
    if norm in ("", "..") or norm.startswith(f"..{os.sep}"):
        return
    st = resolved.stat()
    ident = (st.st_dev, st.st_ino)
    existing = claimed.get(norm)
    if existing is not None and existing != ident:
        return
    claimed[norm] = ident
    dest_map[out_entry] = norm


def materialize_rtl_filelist(cfg) -> MaterializedFilelist:
    """Write a temporary filelist and explicit destination plan for multi-entry ``design.rtl``.

    Nested filelists have their source and ``+incdir+`` paths rebased while
    preserving supported compiler directives (such as ``+define+`` and ``-G``)
    in declaration order. Paths point directly at the real project files
    without copying them into the temporary directory, preserving original
    ``(st_dev, st_ino)`` identities for workspace deduplication.
    """
    temp_dir = tempfile.mkdtemp(prefix="ecc-rtl-")
    filelist_path = Path(temp_dir) / "filelist"
    project_root = Path(os.path.realpath(cfg.project_dir))
    source_dests: dict[str, str] = {}
    incdir_dests: dict[str, str] = {}
    claimed_source_dests: dict[str, tuple[int, int]] = {}
    claimed_incdir_dests: dict[str, tuple[int, int]] = {}

    try:
        with filelist_path.open("w", encoding="utf-8") as handle:
            for entry in cfg.design_rtl:
                resolved_input = _resolve_path(cfg.project_dir, entry)
                resolved_entry = resolve_entry_path(resolved_input, cfg.project_dir)
                if os.path.splitext(resolved_entry)[1].lower() in FILELIST_SUFFIXES:
                    nested_dir = filelist_base_dir(resolved_entry)
                    nested_root = Path(nested_dir)
                    nested_prefix = (
                        str(nested_root.relative_to(project_root))
                        if nested_root.is_relative_to(project_root)
                        else "."
                    )
                    nested_text = Path(resolved_entry).read_bytes().decode("utf-8")
                    # Validate unsupported options (-f/-v/-y) up front before emitting.
                    parse_filelist_content(nested_text)

                    def _rebase_incdir(
                        incdir: str,
                        *,
                        _nested_dir: str = nested_dir,
                        _nested_root: Path = nested_root,
                        _nested_prefix: str = nested_prefix,
                    ) -> str:
                        real_inc = Path(resolve_real_path(incdir, _nested_dir))
                        inner_rel = _contained_in_tree_rel(
                            incdir, _nested_dir, _nested_root, real_inc
                        )
                        inc_out = resolve_entry_path(incdir, _nested_dir)
                        if inner_rel is not None and real_inc.is_dir():
                            rel_inc = (
                                inner_rel
                                if _nested_prefix == "."
                                else os.path.normpath(os.path.join(_nested_prefix, inner_rel))
                            )
                            inc_out = (
                                _nested_dir
                                if inner_rel == "."
                                else os.path.join(_nested_dir, inner_rel)
                            )
                            _register_dest(
                                inc_out, rel_inc, real_inc, incdir_dests, claimed_incdir_dests
                            )
                        return inc_out

                    for raw_line in nested_text.splitlines():
                        stripped = raw_line.strip()
                        if not stripped or stripped.startswith(("#", "//")):
                            continue
                        if stripped.startswith("+incdir+"):
                            handle.write(rewrite_incdir_line(stripped, _rebase_incdir) + "\n")
                        elif (nested := extract_source_entry(raw_line)) is not None:
                            real_src = Path(resolve_real_path(nested, nested_dir))
                            inner_rel = _contained_in_tree_rel(
                                nested, nested_dir, nested_root, real_src
                            )
                            out_path = resolve_entry_path(nested, nested_dir)
                            if inner_rel is not None and real_src.is_file():
                                rel_dest = (
                                    inner_rel
                                    if nested_prefix == "."
                                    else os.path.normpath(os.path.join(nested_prefix, inner_rel))
                                )
                                out_path = os.path.join(nested_dir, inner_rel)
                                _register_dest(
                                    out_path,
                                    rel_dest,
                                    real_src,
                                    source_dests,
                                    claimed_source_dests,
                                )
                            handle.write(format_filelist_path(out_path) + "\n")
                        else:
                            # Preserve pass-through compiler directives (+define+, -G, ...).
                            handle.write(stripped + "\n")
                else:
                    expanded_entry = os.path.expanduser(os.path.expandvars(entry))
                    real_src = Path(resolve_real_path(resolved_input, cfg.project_dir))
                    inner_rel = _contained_in_tree_rel(
                        expanded_entry, cfg.project_dir, project_root, real_src
                    )
                    out_path = resolved_entry
                    if inner_rel is not None and real_src.is_file():
                        out_path = os.path.join(cfg.project_dir, inner_rel)
                        _register_dest(
                            out_path, inner_rel, real_src, source_dests, claimed_source_dests
                        )
                    handle.write(format_filelist_path(out_path) + "\n")
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return MaterializedFilelist(
        path=filelist_path,
        source_dests=source_dests,
        incdir_dests=incdir_dests,
    )
