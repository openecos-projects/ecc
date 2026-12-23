import os
import sys
from collections.abc import Sequence

# rich truncates an over-wide table cell (typer's help tables squeeze a long
# option name when the terminal is narrow) with "…", which an ASCII stdout
# cannot encode (#654). The squeeze only affects the longest option rows
# below 90 columns, and an ASCII stdout is nearly always a pipe whose width
# is arbitrary, so give the renderer a floor instead of letting the write
# raise UnicodeEncodeError.
_ASCII_RENDER_WIDTH = 100


def _ensure_ascii_render_width() -> None:
    """Widen rich's render width when stdout cannot encode non-ASCII text."""
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower()
    normalized = encoding.replace("-", "").replace("_", "").replace(".", "")
    if not normalized.startswith(("ascii", "ansix34")):
        return
    try:
        current = int(os.environ.get("COLUMNS", "0"))
    except ValueError:
        current = 0
    if current < _ASCII_RENDER_WIDTH:
        os.environ["COLUMNS"] = str(_ASCII_RENDER_WIDTH)


def run(
    argv: Sequence[str] | None = None,
) -> int:
    raw = list(argv) if argv is not None else sys.argv[1:]
    from chipcompiler.cli.app import invoke_typer_app

    # The width only matters while rich renders, so restore it afterwards:
    # tests and embedders must not inherit the floor.
    previous_columns = os.environ.get("COLUMNS")
    _ensure_ascii_render_width()
    try:
        return invoke_typer_app(raw)
    finally:
        if previous_columns is None:
            os.environ.pop("COLUMNS", None)
        else:
            os.environ["COLUMNS"] = previous_columns


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
