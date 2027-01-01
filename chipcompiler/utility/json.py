#!/usr/bin/env python

import gzip
import io
import json
import logging
import os
import tempfile
import threading
import zlib
from collections.abc import Iterator, Mapping
from contextlib import suppress
from math import isfinite
from pathlib import Path
from typing import Any, overload

from .compressed_io import atomic_gzip, open_text_maybe_gzip
from .file import PostReplaceFsyncError, default_file_mode, ensure_user_rw_mode

logger = logging.getLogger(__name__)
_LAST_JSON_WRITE_POST_REPLACE_ERROR = threading.local()


def consume_last_json_write_post_replace_error() -> OSError | None:
    """Return and clear any post-replace directory ``fsync`` error from ``json_write`` (R15-06)."""
    err: OSError | None = getattr(_LAST_JSON_WRITE_POST_REPLACE_ERROR, "error", None)
    _LAST_JSON_WRITE_POST_REPLACE_ERROR.error = None
    return err


def _load_json(path: Path) -> object:
    """Parse a JSON file, or return None (with a warning) when it cannot be read."""
    if not path.is_file():
        return None
    try:
        with open_text_maybe_gzip(path) as f:
            return json.load(f)
    except (
        json.JSONDecodeError,
        UnicodeDecodeError,
        gzip.BadGzipFile,
        EOFError,
        zlib.error,
    ) as exc:
        # Expected for truncated or hand-edited files: one line, no traceback.
        logger.warning("Failed to parse JSON file %s: %s", path, exc)
        return None
    except Exception:
        logger.warning("Failed to read JSON file: %s", path, exc_info=True)
        return None


def json_read(file_path: str | Path) -> dict:
    """
    Read a JSON file and return its content as a dictionary.

    Returns {} on any error (missing file, parse error, I/O error) and when the
    file holds something other than a JSON object.
    Use json_read_strict() for mandatory configuration files where
    failure must be distinguishable from valid empty JSON.
    """
    data = _load_json(Path(file_path))
    return data if isinstance(data, dict) else {}


class JsonReadError(Exception):
    """Raised by json_read_strict when a mandatory JSON file cannot be read."""


def json_read_strict(file_path: str | Path) -> dict:
    """
    Read a mandatory JSON file, raising on any failure.

    Unlike json_read(), this function distinguishes between:
    - valid empty JSON object (returns {})
    - missing file (raises FileNotFoundError)
    - invalid/corrupt JSON (raises JsonReadError)
    - I/O error (raises OSError)

    Use this for mandatory configuration and state files where
    an empty {} result would cause incorrect downstream behavior.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Required JSON file not found: {path}")

    try:
        with open_text_maybe_gzip(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, gzip.BadGzipFile, EOFError, zlib.error) as e:
        raise JsonReadError(f"Invalid JSON in {path}: {e}") from e
    except UnicodeDecodeError as e:
        # JSON must be UTF-8; undecodable content is invalid JSON.
        raise JsonReadError(f"Invalid JSON in {path}: {e}") from e
    except OSError as e:
        raise JsonReadError(f"Failed to read {path}: {e}") from e


def json_write(file_path: str | Path, data: object = None, indent: int | None = 4) -> bool:
    """
    Write a dictionary to a JSON file.
    """
    _LAST_JSON_WRITE_POST_REPLACE_ERROR.error = None
    if data is None:
        data = {}

    tmp_path = None
    path = Path(file_path)
    separators = (",", ":") if indent is None else None
    try:
        if path.suffix == ".gz":
            with atomic_gzip(path) as stream, io.TextIOWrapper(stream, encoding="utf-8") as f:
                json.dump(data, f, indent=indent, separators=separators)
        else:
            target_path = path.expanduser().resolve()
            directory = target_path.parent
            existing_mode = None
            if target_path.exists():
                existing_mode = target_path.stat().st_mode
            target_mode = (
                ensure_user_rw_mode(existing_mode)
                if existing_mode is not None
                else default_file_mode()
            )
            with tempfile.NamedTemporaryFile(
                "w",
                dir=directory,
                delete=False,
                prefix=f".{path.name}.",
                suffix=".tmp",
            ) as f:
                tmp_path = Path(f.name)
                json.dump(data, f, indent=indent, separators=separators)
                f.flush()
                os.fchmod(f.fileno(), target_mode)
                os.fsync(f.fileno())
            tmp_path.replace(target_path)
            tmp_path = None
            # R14-F09 / R15-06: Durably fsync parent directory after atomic rename; record any
            # post-replace durability error so transactional callers reconcile both projections.
            try:
                dir_fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError as fsync_exc:
                _LAST_JSON_WRITE_POST_REPLACE_ERROR.error = PostReplaceFsyncError(
                    fsync_exc.errno,
                    fsync_exc.strerror or str(fsync_exc),
                    str(target_path),
                )
                raise
        return True
    except Exception:
        logger.error("Failed to write JSON file: %s", path, exc_info=True)
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()
        return False


def dict_to_str(d, indent=0):
    """
    Render nested dictionaries as ASCII tables for log output.

    - Scalar values and simple lists are rendered as a two-column key/value table.
    - Nested dictionaries become titled sections.
    - Lists of dictionaries become row tables with an index column.
    """

    def _render_dict_block(
        mapping: dict,
        lines: list[str],
        base_indent: int,
        depth: int,
        title: str | None,
        *,
        is_root: bool = False,
    ) -> None:
        current_indent = base_indent + depth

        if title is not None:
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"{'  ' * current_indent}[{title}]")

        pending_rows = []
        child_depth = depth if is_root else depth + 1

        for key, value in mapping.items():
            if isinstance(value, dict):
                _flush_key_value_rows(lines, pending_rows, current_indent)
                _render_dict_block(
                    value,
                    lines,
                    base_indent=base_indent,
                    depth=child_depth,
                    title=str(key),
                    is_root=False,
                )
                continue

            if isinstance(value, list) and not _is_inline_list(value):
                _flush_key_value_rows(lines, pending_rows, current_indent)
                _render_list_block(
                    value,
                    lines,
                    base_indent=base_indent,
                    depth=child_depth,
                    title=str(key),
                )
                continue

            pending_rows.append([str(key), _format_inline_value(value)])

        _flush_key_value_rows(lines, pending_rows, current_indent)

    def _render_list_block(
        values: list, lines: list[str], base_indent: int, depth: int, title: str
    ) -> None:
        current_indent = base_indent + depth

        if lines and lines[-1] != "":
            lines.append("")
        lines.append(f"{'  ' * current_indent}[{title}]")

        if not values:
            _append_table(lines, _build_table(["#", "Value"], [["-", "[]"]], current_indent))
            return

        if all(isinstance(item, dict) for item in values):
            headers = _collect_headers(values)
            rows = []
            for index, item in enumerate(values, start=1):
                rows.append(
                    [str(index)]
                    + [_format_inline_value(item.get(header, "")) for header in headers]
                )
            _append_table(lines, _build_table(["#"] + headers, rows, current_indent))
            return

        rows = [
            [str(index), _format_inline_value(item)] for index, item in enumerate(values, start=1)
        ]
        _append_table(lines, _build_table(["#", "Value"], rows, current_indent))

    def _flush_key_value_rows(lines: list[str], rows: list[list[str]], indent: int) -> None:
        if not rows:
            return

        _append_table(lines, _build_table(["Key", "Value"], rows, indent))
        rows.clear()

    def _append_table(lines: list[str], table_lines: list[str]) -> None:
        if not table_lines:
            return

        if lines and lines[-1] != "" and not lines[-1].lstrip().startswith("["):
            lines.append("")
        lines.extend(table_lines)

    def _build_table(headers: list[str], rows: list[list[str]], indent: int) -> list[str]:
        string_rows = [[_normalize_cell(cell) for cell in row] for row in rows]
        widths = [len(str(header)) for header in headers]

        for row in string_rows:
            for index, cell in enumerate(row):
                widths[index] = max(widths[index], len(cell))

        prefix = "  " * indent
        border = prefix + "+-" + "-+-".join("-" * width for width in widths) + "-+"
        header_line = (
            prefix
            + "| "
            + " | ".join(str(header).ljust(widths[index]) for index, header in enumerate(headers))
            + " |"
        )

        table_lines = [border, header_line, border]
        for row in string_rows:
            table_lines.append(
                prefix
                + "| "
                + " | ".join(cell.ljust(widths[index]) for index, cell in enumerate(row))
                + " |"
            )
        table_lines.append(border)
        return table_lines

    def _collect_headers(items: list[dict]) -> list[str]:
        headers = []
        seen = set()
        for item in items:
            for key in item:
                key_str = str(key)
                if key_str not in seen:
                    seen.add(key_str)
                    headers.append(key_str)
        return headers

    def _is_inline_list(values: list) -> bool:
        return all(not isinstance(item, (dict, list)) for item in values)

    def _format_inline_value(value) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            formatted_items = []
            for item in value:
                if isinstance(item, (dict, list)):
                    formatted_items.append(json.dumps(item, ensure_ascii=False, sort_keys=False))
                else:
                    formatted_items.append(_format_inline_value(item))
            return "[" + ", ".join(formatted_items) + "]"
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, sort_keys=False)
        return str(value)

    def _normalize_cell(value) -> str:
        return str(value).replace("\n", "\\n")

    if not isinstance(d, dict):
        return _format_inline_value(d)

    lines = []
    _render_dict_block(d, lines, base_indent=indent, depth=0, title=None, is_root=True)
    return "\n".join(lines)


def finite_number(value: object) -> int | float | None:
    """Return value when it is a finite int/float, else None.

    bool is rejected (it is an int subclass), and an int too large for
    isfinite() counts as not finite instead of raising OverflowError.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if isfinite(value) else None
    except OverflowError:
        return None


class JsonObject(Mapping[str, Any]):
    """Read-only view of a parsed JSON object with typed getters.

    Each getter returns the value only when it has the requested type and
    otherwise the default, so a missing key and a wrongly typed one read the
    same. Nested objects come back as views over the same data, not copies.
    """

    __slots__ = ("_data",)

    def __init__(self, data: object = None):
        self._data: Mapping[str, Any] = data if isinstance(data, Mapping) else {}

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"JsonObject({dict(self._data)!r})"

    @overload
    def get_str(self, key: str) -> str: ...
    @overload
    def get_str(self, key: str, default: str) -> str: ...
    @overload
    def get_str(self, key: str, default: None) -> str | None: ...
    def get_str(self, key: str, default: str | None = "") -> str | None:
        value = self._data.get(key)
        return value if isinstance(value, str) else default

    def get_number(self, key: str) -> int | float | None:
        return finite_number(self._data.get(key))

    def get_list(self, key: str) -> list:
        value = self._data.get(key)
        return value if isinstance(value, list) else []

    def get_obj(self, key: str) -> "JsonObject":
        return JsonObject(self._data.get(key))


def json_read_object(file_path: str | Path) -> JsonObject:
    """Read a JSON file as a JsonObject; empty on any error or non-object document."""
    return JsonObject(_load_json(Path(file_path)))
