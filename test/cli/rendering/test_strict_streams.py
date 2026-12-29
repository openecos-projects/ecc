import io
import json

import pytest

from chipcompiler.cli.core.types import CommandResult, OutputMode
from chipcompiler.cli.rendering.render import render_result, render_text


@pytest.mark.parametrize("mode", list(OutputMode))
@pytest.mark.parametrize("encoding", ["ascii", "utf-8"])
def test_non_ascii_paths_and_area_render_on_strict_streams(mode, encoding):
    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    record = {"project": "版图/a", "area": "12 µm²", "list": ["世界"]}
    render_result(CommandResult.ok([record]), mode, file=stream, color=False)
    stream.flush()
    output = stream.buffer.getvalue().decode(encoding)
    if mode == OutputMode.JSON:
        assert json.loads(output) == [record]
    if encoding == "ascii":
        assert output.isascii()
        assert r"\u7248" in output
        if mode != OutputMode.JSON:
            assert "um^2" in output
    else:
        assert "版图/a" in output and "µm²" in output


def test_text_records_escape_unencodable_fields():
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict")
    render_text(({"design": "核心", "area": "µm²"},), file=stream)
    stream.flush()
    assert stream.buffer.getvalue().decode("ascii").strip() == r"design=\u6838\u5fc3 area=um^2"
