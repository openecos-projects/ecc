import gzip
from pathlib import Path

import pytest

from chipcompiler.utility.gzip import read_text_maybe_gzip, uncompressed_path, write_text_maybe_gzip


def test_read_text_maybe_gzip_reads_plain_text(tmp_path):
    path = tmp_path / "netlist.v"
    path.write_text("module top; endmodule\n", encoding="utf-8")

    assert read_text_maybe_gzip(path) == "module top; endmodule\n"


def test_uncompressed_path_preserves_plain_input(tmp_path):
    source = tmp_path / "input.spef"
    source.write_bytes(b"SPEF")
    with uncompressed_path(source) as exposed:
        assert exposed == source
    assert source.read_bytes() == b"SPEF"


def test_uncompressed_path_cleans_up_after_reader_failure(tmp_path):
    source = tmp_path / "input.spef.gz"
    source.write_bytes(gzip.compress(b"SPEF"))
    scratch = tmp_path / "scratch"
    with (
        pytest.raises(RuntimeError, match="reader failure"),
        uncompressed_path(source, scratch) as exposed,
    ):
        assert Path(exposed).read_bytes() == b"SPEF"
        raise RuntimeError("reader failure")
    assert list(scratch.iterdir()) == []
    assert gzip.decompress(source.read_bytes()) == b"SPEF"


def test_uncompressed_path_cleans_up_invalid_gzip(tmp_path):
    source = tmp_path / "input.spef.gz"
    source.write_bytes(b"invalid gzip")
    scratch = tmp_path / "scratch"
    with pytest.raises(gzip.BadGzipFile), uncompressed_path(source, scratch):
        pytest.fail("invalid gzip must not reach the reader")
    assert list(scratch.iterdir()) == []


def test_read_text_maybe_gzip_reads_gzip_text(tmp_path):
    path = tmp_path / "netlist.v.gz"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        file.write("module top; endmodule\n")

    assert read_text_maybe_gzip(path) == "module top; endmodule\n"


def test_write_text_maybe_gzip_writes_gzip_text(tmp_path):
    path = tmp_path / "netlist.v.gz"

    write_text_maybe_gzip(path, "module top; endmodule\n")

    with gzip.open(path, "rt", encoding="utf-8") as file:
        assert file.read() == "module top; endmodule\n"


def test_read_text_plain_content_in_gz_named_file(tmp_path):
    # Some tools write plain text into a .gz-named file
    # (e.g. yosys built without zlib). The reader must fall back
    # to plain text instead of raising BadGzipFile.
    path = tmp_path / "netlist.v.gz"
    path.write_text("module top(); endmodule", encoding="utf-8")

    assert "module top" in read_text_maybe_gzip(path)


def test_read_text_maybe_gzip_detects_gzip_without_the_suffix(tmp_path):
    path = tmp_path / "design.def"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        file.write("DESIGN top ;\n")

    assert read_text_maybe_gzip(path) == "DESIGN top ;\n"
