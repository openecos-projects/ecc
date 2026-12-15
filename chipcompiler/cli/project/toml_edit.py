"""Text-level ecc.toml editing shared by the param and pdk handlers.

Edits preserve the surrounding file layout (comments, ordering, indentation)
so repeated `param set`/`pdk set-root` calls do not churn the config file.
"""

import math
import re
import tomllib
from copy import deepcopy

_ANY_SECTION_HEADER_RE = re.compile(
    r"^[ \t]*(?:\[\[([^\]]+)\]\]|\[([^\]]+)\])[ \t]*(?:#[^\n]*)?\r?$", re.MULTILINE
)
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_REMOVED = object()

# Generic assignment line; the key span may be blanked by string masking, so
# callers compare the ORIGINAL text's key token, not the masked match.
# Group 1 ends right after the structural '=' so spaces in masked values are not consumed.
_ASSIGNMENT_LINE_RE = re.compile(r"^([ \t]*[^=\n]+=)[^\n]*$", re.MULTILINE)


def _split_dotted_key(raw: str) -> list[str]:
    """Semantic segments of a TOML dotted key, preserving quoted whitespace and escapes."""
    stripped = raw.strip()
    if not stripped:
        return [""]
    try:
        parsed = tomllib.loads(f"{stripped} = 0\n")
    except tomllib.TOMLDecodeError:
        return [stripped]
    segments: list[str] = []
    node: object = parsed
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        segments.append(key)
    return segments


def _find_assignment_segments(
    masked_body: str, original_body: str, segments: list[str]
) -> re.Match | None:
    """Locate an assignment matching *segments* semantically in a masked section body.

    String masking blanks quoted keys, so candidate lines come from the masked
    body while the key token is read from the original text at the same offsets.
    """
    for m in _ASSIGNMENT_LINE_RE.finditer(masked_body):
        key_token = original_body[m.start() : m.end(1) - 1]
        if _split_dotted_key(key_token) == segments:
            return m
    return None


def _replace_assignment_value(section_body: str, key_match: re.Match, value_str: str) -> str:
    """Replace only the value span of *key_match*, preserving original prefix/quoting."""
    val_start = key_match.end(1)
    while val_start < len(section_body) and section_body[val_start] in (" ", "\t"):
        val_start += 1
    prefix = section_body[key_match.start() : val_start]
    end = _extend_value_span(section_body, key_match.end())
    return section_body[: key_match.start()] + prefix + value_str + section_body[end:]


def _find_assignment(masked_body: str, original_body: str, name: str) -> re.Match | None:
    """Locate ``name = ...`` in a masked section body, matching the key semantically."""
    return _find_assignment_segments(masked_body, original_body, [name])


def _format_dotted_key(segments: list[str]) -> str:
    return ".".join(seg if _BARE_KEY_RE.match(seg) else format_toml_value(seg) for seg in segments)


def _iter_table_sections(
    text: str,
) -> list[tuple[re.Match | None, list[str], int, int, bool]]:
    """Return ``(header_match, table_segments, body_start, body_end, is_array)``."""
    masked = _mask_non_structural(text)
    headers = list(_ANY_SECTION_HEADER_RE.finditer(masked))
    sections: list[tuple[re.Match | None, list[str], int, int, bool]] = []
    root_end = headers[0].start() if headers else len(text)
    sections.append((None, [], 0, root_end, False))
    for index, m in enumerate(headers):
        is_array = m.group(1) is not None
        group = 1 if is_array else 2
        raw_header = text[m.start(group) : m.end(group)]
        nl = text.find("\n", m.end())
        body_start = len(text) if nl == -1 else nl + 1
        body_end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        sections.append((m, _split_dotted_key(raw_header), body_start, body_end, is_array))
    return sections


def _find_dotted_target(
    text: str, target_segments: list[str], name: str
) -> tuple[str, re.Match | None, int, int, list[str], re.Match | None] | None:
    """Find a dotted-key assignment (or sibling prefix) in an ancestor/root table."""
    full_segments = [*target_segments, name]
    sibling_match: tuple[str, re.Match | None, int, int, list[str], re.Match | None] | None = None
    for header_match, table_segments, body_start, body_end, is_array in _iter_table_sections(text):
        if is_array:
            continue
        if (
            len(table_segments) >= len(full_segments)
            or full_segments[: len(table_segments)] != table_segments
        ):
            continue
        rel_segments = full_segments[len(table_segments) :]
        section_body = text[body_start:body_end]
        masked_body = _mask_non_structural(section_body)
        exact = _find_assignment_segments(masked_body, section_body, rel_segments)
        if exact is not None:
            return ("exact", header_match, body_start, body_end, rel_segments, exact)
        if sibling_match is None and len(table_segments) < len(target_segments):
            prefix = target_segments[len(table_segments) :]
            for m in _ASSIGNMENT_LINE_RE.finditer(masked_body):
                key_token = section_body[m.start() : m.end(1) - 1]
                segs = _split_dotted_key(key_token)
                if len(segs) > len(prefix) and segs[: len(prefix)] == prefix:
                    sibling_match = (
                        "sibling",
                        header_match,
                        body_start,
                        body_end,
                        rel_segments,
                        None,
                    )
                    break
    return sibling_match


def _has_parsed_key(text: str, target_table: str, name: str) -> bool:
    try:
        data: object = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False
    for part in target_table.split("."):
        if not isinstance(data, dict):
            return False
        data = data.get(part)
    return isinstance(data, dict) and name in data


def _normalize_toml_value(value: object) -> object:
    if isinstance(value, (list, tuple)):
        return [_normalize_toml_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _normalize_toml_value(v) for k, v in value.items()}
    return value


def _toml_equal(left: object, right: object) -> bool:
    """Type-aware TOML equality: distinguishes ``1`` from ``True`` and matches NaN."""
    if type(left) is not type(right):
        return False
    if isinstance(left, float) and isinstance(right, float):
        return (math.isnan(left) and math.isnan(right)) or left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _toml_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_toml_equal(left[k], right[k]) for k in left)
    return left == right


def _removal_candidates(expected: dict, table_segments: list[str]) -> list[dict]:
    """Valid post-removal TOML documents allowing empty trailing tables along the path."""
    candidates = [expected]
    current = deepcopy(expected)
    parents: list[tuple[dict, str]] = []
    node: object = current
    for seg in table_segments:
        if not isinstance(node, dict) or seg not in node:
            return candidates
        parents.append((node, seg))
        node = node[seg]
    for parent, key in reversed(parents):
        if isinstance(parent.get(key), dict) and not parent[key]:
            del parent[key]
            candidates.append(deepcopy(current))
        else:
            break
    return candidates


def _verify_scoped_edit(
    original: str,
    updated: str,
    target_table: str,
    name: str,
    *,
    expected_value: object = _REMOVED,
) -> str:
    try:
        before = tomllib.loads(original)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"malformed ecc.toml: {exc}") from exc
    try:
        after = tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"cannot safely update {target_table}.{name} in ecc.toml: {exc}") from exc

    table_segments = target_table.split(".")
    expected = deepcopy(before)
    if expected_value is _REMOVED:
        node: object = expected
        for seg in table_segments:
            if not isinstance(node, dict) or seg not in node:
                raise ValueError(
                    f"cannot safely remove {target_table}.{name} from ecc.toml: key missing"
                )
            node = node[seg]
        if not isinstance(node, dict) or name not in node:
            raise ValueError(
                f"cannot safely remove {target_table}.{name} from ecc.toml: key missing"
            )
        del node[name]
        if not any(
            _toml_equal(after, candidate)
            for candidate in _removal_candidates(expected, table_segments)
        ):
            raise ValueError(
                f"cannot safely remove {target_table}.{name} from ecc.toml: "
                "edit altered unexpected keys"
            )
    else:
        cursor: dict = expected
        for seg in table_segments:
            child = cursor.get(seg)
            if child is None:
                child = {}
                cursor[seg] = child
            elif not isinstance(child, dict):
                raise ValueError(
                    f"cannot safely update {target_table}.{name} in ecc.toml: "
                    f"{seg!r} is not a table"
                )
            cursor = child
        cursor[name] = _normalize_toml_value(expected_value)
        if not _toml_equal(after, expected):
            raise ValueError(
                f"cannot safely update {target_table}.{name} in ecc.toml: "
                "edit altered unexpected keys"
            )
    return updated


def _mask_non_structural(text: str) -> str:
    """Return a same-length text with strings, comments, and nested []/{} values blanked.

    Table/array headers and top-level assignments only exist at bracket depth 0
    outside strings and comments. Blanking deeper values prevents multiline
    array elements such as ``["flow"]`` or inline-table keys from matching as
    top-level headers or assignments while preserving exact offsets and newlines.
    """
    chars = list(text)
    pos = 0
    n = len(text)
    depth = 0
    line_start = True
    while pos < n:
        ch = text[pos]
        if ch == "\n":
            line_start = True
            pos += 1
            continue
        if ch == "#":
            nl = text.find("\n", pos)
            end = n if nl == -1 else nl
            for i in range(pos, end):
                chars[i] = " "
            pos = end
            continue
        if ch in ('"', "'"):
            end = _skip_string(text, pos)
            for i in range(pos, min(end, n)):
                if chars[i] != "\n":
                    chars[i] = " "
            line_start = False
            pos = max(end, pos + 1)
            continue
        if depth == 0 and line_start and ch == "[":
            line_start = False
            pos += 1
            while pos < n and text[pos] != "\n":
                if text[pos] == "#":
                    nl = text.find("\n", pos)
                    end = n if nl == -1 else nl
                    for i in range(pos, end):
                        chars[i] = " "
                    pos = end
                    break
                if text[pos] in ('"', "'"):
                    end = _skip_string(text, pos)
                    for i in range(pos, min(end, n)):
                        if chars[i] != "\n":
                            chars[i] = " "
                    pos = max(end, pos + 1)
                    continue
                pos += 1
            continue
        if ch in "[{":
            depth += 1
            chars[pos] = " "
            line_start = False
            pos += 1
            continue
        if ch in "]}":
            if depth > 0:
                depth -= 1
            chars[pos] = " "
            line_start = False
            pos += 1
            continue
        if depth > 0:
            chars[pos] = " "
            line_start = False
            pos += 1
            continue
        if ch not in (" ", "\t"):
            line_start = False
        pos += 1
    return "".join(chars)


def find_table_span(text: str, table_name: str) -> tuple[int, int] | None:
    """Return (body_start, body_end) for a TOML table, or None."""
    target_segments = table_name.split(".")
    for header_match, table_segments, body_start, body_end, is_array in _iter_table_sections(text):
        if header_match is not None and not is_array and table_segments == target_segments:
            return body_start, body_end
    return None


def _skip_string(segment: str, start: int) -> int:
    """Return the index just past the TOML string starting at segment[start]."""
    quote = segment[start]
    triple = segment[start : start + 3]
    if triple in ('"""', "'''"):
        end = start + 3
        while end < len(segment):
            if quote == '"' and segment.startswith("\\", end):
                end += 2
                continue
            if segment.startswith(triple, end):
                run_end = end + 3
                # TOML allows up to two literal quotes right before the closing triple.
                while run_end < len(segment) and segment[run_end] == quote and run_end - end < 5:
                    run_end += 1
                return run_end
            end += 1
        return len(segment)
    end = start + 1
    while end < len(segment):
        if quote == '"' and segment[end] == "\\":
            end += 2
            continue
        if segment[end] == quote:
            return end + 1
        end += 1
    return len(segment)


def _toml_code_depth(segment: str) -> int:
    """Net []/{} depth of a TOML fragment, skipping strings and comments.

    Bracket characters inside quoted strings, triple-quoted strings, or
    comments are content, not structure: counting them would make a value
    like "alu[rev" look multiline and swallow following keys.
    """
    depth = 0
    i = 0
    while i < len(segment):
        ch = segment[i]
        if ch == "#":
            nl = segment.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
        elif ch in ('"', "'"):
            i = _skip_string(segment, i)
        elif ch in "[{":
            depth += 1
            i += 1
        elif ch in "]}":
            depth -= 1
            i += 1
        else:
            i += 1
    return depth


def _extend_value_span(text: str, match_end: int) -> int:
    """Return the index immediately after a TOML assignment's value.

    Stops before any trailing spaces, same-line ``# comment``, or line break so
    in-place value updates preserve comments on the same line byte-for-byte.
    """
    pos = text.rfind("\n", 0, match_end) + 1
    n = len(text)
    depth = 0
    last_value_end = pos
    while pos < n:
        ch = text[pos]
        if ch == "#":
            if depth <= 0:
                return last_value_end
            nl = text.find("\n", pos)
            if nl == -1:
                return last_value_end
            pos = nl + 1
            continue
        if ch in ('"', "'"):
            pos = _skip_string(text, pos)
            last_value_end = pos
            continue
        if ch == "\n" and depth <= 0:
            return last_value_end
        if ch in "[{":
            depth += 1
            pos += 1
            last_value_end = pos
            continue
        if ch in "]}":
            depth -= 1
            pos += 1
            last_value_end = pos
            continue
        if ch not in (" ", "\t", "\r", "\n"):
            last_value_end = pos + 1
        pos += 1
    return last_value_end


def _extend_multiline_value(text: str, match_end: int) -> int:
    """Return the end of the (possibly multiline) TOML value at the match.

    Shares :func:`_skip_string` with structural masking so single-line,
    multiline, and four-/five-quote TOML string endings resolve identically.
    """
    pos = text.rfind("\n", 0, match_end) + 1
    n = len(text)
    depth = 0
    while pos < n:
        ch = text[pos]
        if ch == "#":
            # A comment ends the value only at the top level; inside a
            # bracket collection it decorates the line and the collection
            # continues on the next line.
            nl = text.find("\n", pos)
            if nl == -1:
                return n
            if depth <= 0:
                return nl + 1
            pos = nl + 1
            continue
        if ch in ('"', "'"):
            pos = _skip_string(text, pos)
            continue
        if ch == "\n" and depth <= 0:
            # Inside a bracket collection a line break is insignificant; at
            # the top level the value ends with this physical line.
            return pos + 1
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        pos += 1
    return n


_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def format_toml_value(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        out = []
        for ch in val:
            escaped = _ESCAPES.get(ch)
            if escaped:
                out.append(escaped)
            elif ord(ch) < 0x20 or ch == "\x7f":
                out.append(f"\\u{ord(ch):04X}")
            else:
                out.append(ch)
        return f'"{"".join(out)}"'
    if isinstance(val, (list, tuple)):
        items = ", ".join(format_toml_value(v) for v in val)
        return f"[{items}]"
    if isinstance(val, dict):
        items = ", ".join(
            f"{format_toml_value(str(key))} = {format_toml_value(value)}"
            for key, value in val.items()
        )
        return f"{{{items}}}"
    raise ValueError(f"value has no TOML representation: {val!r}")


def _newline_for(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


# TODO: Move ecc.toml parameter editing into chipcompiler.data.project_config_edit
# or the future EccTomlConfig owner. CLI should only call the edit operation and
# translate its result into command records.
def set_scoped_key(text: str, target_table: str, name: str, value: object) -> str:
    value_str = format_toml_value(value)
    nl = _newline_for(text)

    span = find_table_span(text, target_table)
    if span is None:
        dotted = _find_dotted_target(text, target_table.split("."), name)
        if dotted is not None:
            kind, _header, body_start, body_end, rel_segments, key_match = dotted
            section_body = text[body_start:body_end]
            if kind == "exact" and key_match is not None:
                new_body = _replace_assignment_value(section_body, key_match, value_str)
                return _verify_scoped_edit(
                    text,
                    text[:body_start] + new_body + text[body_end:],
                    target_table,
                    name,
                    expected_value=value,
                )
            insert = f"{_format_dotted_key(rel_segments)} = {value_str}{nl}"
            return _verify_scoped_edit(
                text,
                text[:body_start] + insert + text[body_start:],
                target_table,
                name,
                expected_value=value,
            )
        params_span = find_table_span(text, "params")
        if params_span is None:
            updated = text.rstrip() + f"{nl}{nl}[{target_table}]{nl}{name} = {value_str}{nl}"
            return _verify_scoped_edit(text, updated, target_table, name, expected_value=value)
        body_start, body_end = params_span
        insert = f"{nl}{nl}[{target_table}]{nl}{name} = {value_str}"
        next_header = _ANY_SECTION_HEADER_RE.search(_mask_non_structural(text), body_start)
        if next_header:
            pos = next_header.start()
            updated = text[:pos] + insert + nl + text[pos:]
        else:
            updated = text + insert + nl
        return _verify_scoped_edit(text, updated, target_table, name, expected_value=value)

    body_start, body_end = span
    section_body = text[body_start:body_end]
    # Match assignments on the masked body: key-like text inside a multiline
    # string or nested value must never be edited as a real assignment. The key
    # token itself is compared semantically on the original text so quoted
    # keys ("timeout" = ...) are recognized.
    masked_body = _mask_non_structural(section_body)
    key_match = _find_assignment(masked_body, section_body, name)

    if key_match:
        new_body = _replace_assignment_value(section_body, key_match, value_str)
        updated = text[:body_start] + new_body + text[body_end:]
    else:
        insert = f"{name} = {value_str}{nl}"
        sep = nl if body_start == len(text) and text and not text.endswith("\n") else ""
        updated = text[:body_start] + sep + insert + text[body_start:]
    return _verify_scoped_edit(text, updated, target_table, name, expected_value=value)


def remove_scoped_key(text: str, target_table: str, name: str) -> str | None:
    nl = _newline_for(text)
    target_segments = target_table.split(".")
    header_match: re.Match | None = None
    is_dotted = False
    found_section = next(
        (
            (hdr, start, end)
            for hdr, segs, start, end, is_array in _iter_table_sections(text)
            if hdr is not None and not is_array and segs == target_segments
        ),
        None,
    )
    key_match: re.Match | None = None
    body_start = 0
    body_end = 0
    section_body = ""
    if found_section is not None:
        header_match, body_start, body_end = found_section
        section_body = text[body_start:body_end]
        # Match only the value's first line; _extend_multiline_value walks to the
        # true end of a multiline value, including its terminating newline.
        # Assignments are located on the masked body (see set_scoped_key).
        masked_body = _mask_non_structural(section_body)
        key_match = _find_assignment(masked_body, section_body, name)
    else:
        dotted = _find_dotted_target(text, target_segments, name)
        if dotted is not None and dotted[0] == "exact" and dotted[5] is not None:
            _kind, header_match, body_start, body_end, _rel_segments, key_match = dotted
            is_dotted = True
            section_body = text[body_start:body_end]

    if key_match is None:
        if _has_parsed_key(text, target_table, name):
            raise ValueError(
                f"cannot safely remove {target_table}.{name} from non-assignment declaration"
            )
        return None

    end = _extend_multiline_value(section_body, key_match.end())
    new_body = section_body[: key_match.start()] + section_body[end:]
    remaining_keys = [line for line in new_body.strip().split("\n") if line.strip()]
    if not remaining_keys and header_match is not None and not is_dotted:
        header_start = header_match.start()
        result = text[:header_start].rstrip("\r\n") + nl + text[body_end:].lstrip("\r\n")
        result = result if result.strip() else ""
        return _verify_scoped_edit(text, result, target_table, name)
    result = text[:body_start] + new_body + text[body_end:]
    return _verify_scoped_edit(text, result, target_table, name)


def set_pdk_root(text: str, value: str) -> str:
    """Set `root = "<value>"` under `[pdk]` (or existing dotted spelling), preserving layout."""
    return set_scoped_key(text, "pdk", "root", value)
