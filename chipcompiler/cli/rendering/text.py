"""Stream encoding and text and plain record renderers."""

import codecs
import json
import math
import sys


def _utf8(target) -> bool:
    return codecs.lookup(getattr(target, "encoding", None) or "utf-8").name == "utf-8"


def stream_text(text: str, file=None) -> str:
    target = file or sys.stdout
    if _utf8(target):
        return text
    text = text.replace("µm²", "um^2").replace("μm²", "um^2")
    return text.encode(target.encoding, "backslashreplace").decode(target.encoding)


class _TextWriter:
    def __init__(self, target):
        self.target = target

    def write(self, text: str) -> int:
        return self.target.write(stream_text(text, self.target))


def render_text(records: tuple[dict, ...], file=None) -> None:
    target = file or sys.stdout
    for record in records:
        parts = []
        for key, value in record.items():
            if value is None:
                continue
            display_key = key[:-4] if key.endswith("_cmd") else key
            if isinstance(value, str) and any(c.isspace() for c in value):
                escaped = value.replace("\\", "\\\\").replace('"', '\\"')
                parts.append(f'{display_key}="{escaped}"')
            else:
                parts.append(f"{display_key}={value}")
        print(stream_text(" ".join(parts), target), file=target)


def render_plain(records: tuple[dict, ...], file=None) -> None:
    target = file or sys.stdout
    for record in records:
        parts = []
        for key, value in record.items():
            if value is None:
                continue
            parts.append(f"{key}={_plain_value(value)}")
        print(stream_text(" ".join(parts), target), file=target)


def _json_value(value):
    """*value* as JSON can express it: a non-finite float inside a collection is null.

    ``json.dumps`` would write ``NaN`` and ``Infinity``, which a JSON parser rejects.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _plain_value(value) -> str:
    # Plain values are parsed, never evaluated: a boolean is written as in
    # JSON, and a list, tuple or mapping is written as JSON (#413).
    if isinstance(value, bool):
        s = "true" if value else "false"
    elif isinstance(value, (list, tuple, dict)):
        s = json.dumps(_json_value(value), ensure_ascii=False, allow_nan=False, default=str)
    else:
        s = str(value)
    if any(c.isspace() for c in s) or "\\" in s or '"' in s or "=" in s:
        # Plain output is one record per line: line breaks and tabs are
        # written as escapes, matching serialize_line_records (#407).
        escaped = (
            s.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    return s
