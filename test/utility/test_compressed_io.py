import errno
import gzip
import os

import pytest

from chipcompiler.utility.compressed_io import (
    compress_file_atomic,
    link_or_copy_atomic,
    move_file_atomic,
    open_text_maybe_gzip,
    verify_gzip_file,
)
from chipcompiler.utility.json import JsonReadError, json_read, json_read_strict, json_write


def test_deterministic_stream_roundtrip_and_magic(tmp_path):
    source = tmp_path / "plain"
    source.write_text("汉字\n" * 100000)
    outputs = [tmp_path / "file.gz", tmp_path / "unsuffixed"]
    for path in outputs:
        compress_file_atomic(source, path)
        verify_gzip_file(path)
    assert outputs[0].read_bytes() == outputs[1].read_bytes()
    for path in [source, *outputs]:
        with open_text_maybe_gzip(path) as stream:
            assert stream.read() == source.read_text()


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"plain",
        gzip.compress(b"{}", mtime=0)[:-2],
        gzip.compress(b"{}", mtime=0)[:-8] + bytes(8),
    ],
    ids=["empty", "plain", "truncated", "corrupted_trailer"],
)
def test_gzip_integrity(tmp_path, bad):
    path = tmp_path / "report.json.gz"
    path.write_bytes(bad)
    with pytest.raises((gzip.BadGzipFile, EOFError)):
        verify_gzip_file(path)
    with pytest.raises(JsonReadError):
        json_read_strict(path)
    assert json_read(path) == {}


def test_failed_publication_does_not_replace_or_leak(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "output.json.gz"
    source.write_bytes(b"values")
    assert json_write(target, {"version": 1})

    def fail(*args):
        raise OSError("simulated failure")

    monkeypatch.setattr(os, "replace", fail)
    assert not json_write(target, {"version": 2})
    for publish in (compress_file_atomic, link_or_copy_atomic):
        with pytest.raises(OSError, match="simulated"):
            publish(source, target)
    assert json_read_strict(target) == {"version": 1}
    assert set(tmp_path.iterdir()) == {source, target}


def test_cross_device_fallback_and_shared_target(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_text("original")
    link_or_copy_atomic(source, target)
    link_or_copy_atomic(source, target)
    assert target.samefile(source)

    def fail(*args):
        raise OSError("different filesystems")

    monkeypatch.setattr(os, "link", fail)
    link_or_copy_atomic(source, target)
    assert target.read_text() == source.read_text()
    assert not target.samefile(source)
    assert set(tmp_path.iterdir()) == {source, target}


def test_move_file_atomic_same_fs_cross_fs_and_failure_preservation(tmp_path, monkeypatch):
    source = tmp_path / "src" / "artifact.txt"
    source.parent.mkdir()
    source.write_text("payload")
    source_ino = source.stat().st_ino
    target = tmp_path / "dst" / "artifact.txt"

    move_file_atomic(source, target)
    assert not source.exists()
    assert target.read_text() == "payload"
    assert target.stat().st_ino == source_ino

    # Moving a path onto itself is a no-op that preserves the file.
    move_file_atomic(target, target)
    assert target.read_text() == "payload"

    # Moving a hardlink onto its twin unlinks the redundant source entry.
    alias = tmp_path / "src" / "alias.txt"
    os.link(target, alias)
    move_file_atomic(alias, target)
    assert not alias.exists()
    assert target.read_text() == "payload"

    # Simulated cross-device EXDEV falls back to atomic copy+replace+unlink.
    cross_src = tmp_path / "src" / "cross.txt"
    cross_dst = tmp_path / "dst" / "cross.txt"
    cross_src.write_text("across")
    real_replace = os.replace

    def exdev_on_source(src, dst):
        if os.fspath(src) == os.fspath(cross_src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", exdev_on_source)
    move_file_atomic(cross_src, cross_dst)
    assert not cross_src.exists()
    assert cross_dst.read_text() == "across"

    # Non-EXDEV failure preserves both source and existing target.
    fail_src = tmp_path / "src" / "keep.txt"
    fail_src.write_text("fresh")
    monkeypatch.setattr(os, "replace", lambda *_: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError, match="boom"):
        move_file_atomic(fail_src, cross_dst)
    assert fail_src.read_text() == "fresh"
    assert cross_dst.read_text() == "across"


def test_compress_file_atomic_remove_source_and_failure_preservation(tmp_path, monkeypatch):
    source = tmp_path / "detail.json"
    target = tmp_path / "detail.json.gz"
    source.write_text('{"ok": true}\n')

    monkeypatch.setattr(os, "replace", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        compress_file_atomic(source, target, verify=True, remove_source=True)
    assert source.is_file()
    assert not target.exists()

    monkeypatch.undo()
    compress_file_atomic(source, target, verify=True, remove_source=True)
    assert not source.exists()
    assert gzip.decompress(target.read_bytes()) == b'{"ok": true}\n'
