import json
import os
import sys

from chipcompiler.cli.core.types import CommandResult, OutputMode
from chipcompiler.cli.rendering.text import (
    _json_value as _json_value,
)
from chipcompiler.cli.rendering.text import (
    _plain_value as _plain_value,
)
from chipcompiler.cli.rendering.text import (
    _TextWriter as _TextWriter,
)
from chipcompiler.cli.rendering.text import (
    _utf8 as _utf8,
)
from chipcompiler.cli.rendering.text import (
    render_plain as render_plain,
)
from chipcompiler.cli.rendering.text import (
    render_text as render_text,
)
from chipcompiler.cli.rendering.text import (
    stream_text as stream_text,
)


def render_markdown(text: str, file=None, *, color: bool, pager: bool = False) -> None:
    from rich.console import Console
    from rich.markdown import Markdown

    # force_terminal tracks color: forcing a terminal on a colorless stream
    # makes rich 15 emit ANSI escapes even with no_color=True.
    console = Console(file=file or sys.stdout, force_terminal=color, no_color=not color)
    # Page only on a real terminal: pydoc picks its pager at import time, so
    # its own isatty check cannot be trusted once the process has been piped.
    if pager and file is None and sys.stdout.isatty():
        # pydoc invokes plain `less`, which escapes ANSI; with no user LESS,
        # default to git's FRX so styled output renders and short docs don't
        # open the pager UI at all.
        saved_less = os.environ.get("LESS")
        if saved_less is None:
            os.environ["LESS"] = "FRX"
        try:
            with console.pager(styles=color):
                console.print(Markdown(text))
        finally:
            if saved_less is None:
                del os.environ["LESS"]
    else:
        console.print(Markdown(text))


def render_result(
    result: CommandResult, mode: OutputMode, file=None, command=None, *, color=True
) -> None:
    target = file or sys.stdout
    if mode == OutputMode.JSON:
        print(
            json.dumps(
                _json_value(list(result.records)),
                ensure_ascii=not _utf8(target),
                indent=2,
                allow_nan=False,
            ),
            file=file or sys.stdout,
        )
    elif mode == OutputMode.PLAIN:
        render_plain(result.records, file=file)
    elif mode == OutputMode.TEXT:
        _render_pretty(
            result,
            file=target if _utf8(target) else _TextWriter(target),
            command=command,
            color=color,
        )
    else:
        render_text(result.records, file=file)


def _render_pretty(result: CommandResult, file=None, command=None, *, color=True) -> None:
    from chipcompiler.cli.rendering.pretty import (
        render_error,
        render_generic_block,
    )

    records = result.records
    if not records:
        return

    first = records[0]

    if result.exit_code != 0 and first.get("kind") == "error":
        render_error(records, file=file, color=color)
        return

    # Command-specific pretty renderers dispatch via the RENDERERS registry
    # (keyed by full command path) before this fallback is reached.
    render_generic_block(records, file=file, color=color)
