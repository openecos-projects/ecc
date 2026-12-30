import errno
import gzip
import json
import shutil
from pathlib import Path

import pytest

from chipcompiler.data import EccData, EccOutput, EccStep, StepEnum, Workspace
from chipcompiler.tools.ecc import rcx_artifacts, spef_io
from chipcompiler.utility import Logger


class FakeLogger(Logger):
    def __init__(self):
        self.infos = []
        self.warnings = []
        self.errors = []

    def info(self, message, *args):
        self.infos.append((message, args))

    def warning(self, message, *args):
        self.warnings.append((message, args))

    def error(self, message, *args):
        self.errors.append((message, args))


@pytest.fixture
def staged_rcx(tmp_path):
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=tmp_path / "data"),
        output=EccOutput(dir=tmp_path / "output"),
    )
    writer = tmp_path / "data/spef_writer"
    writer.mkdir(parents=True)
    corners = []
    for corner, compressed in [("best", False), ("worst", True)]:
        stem = f"gcd_{corner}"
        path = writer / (stem + (".spef.gz" if compressed else ".spef"))
        content = b"*SPEF header\n*C_UNIT 1 FF\n*R_UNIT 1 OHM\n*D_NET n 1\n*CAP\n1 n 1\n*END\n"
        path.write_bytes(gzip.compress(content) if compressed else content)
        electrical = spef_io.read_spef_electrical_summary(path)
        assert electrical is not None
        corners.append(
            {
                "corner": corner,
                "stem": stem,
                "file": path.name,
                "compressed": compressed,
                "size_bytes": path.stat().st_size,
                **electrical,
            }
        )
    summary = writer / "rcx_summary.json"
    summary.write_text(json.dumps({"schema_version": 1, "design": "gcd", "corners": corners}))
    return workspace, step, summary


def test_publish_rcx_summary_without_gzip_scan(staged_rcx, previous_rcx, monkeypatch):
    workspace, step, staged = staged_rcx
    published, previous = previous_rcx
    summary = staged.read_bytes()
    monkeypatch.setattr(
        rcx_artifacts, "read_checked_spef_header", lambda _: pytest.fail("gzip scan")
    )

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
    assert published.read_bytes() == summary
    assert list(published.parent.iterdir()) == [published]
    assert not list(staged.parent.iterdir())
    output = previous.parent
    expected = [output / "gcd_best.spef", output / "gcd_worst.spef.gz"]
    assert sorted(output.iterdir()) == step.output.spef == expected
    assert rcx_artifacts.checked_rcx_outputs(output, expected, summary=published) == expected
    expected[0].write_bytes(b"incomplete")
    with pytest.raises(ValueError, match="size mismatch"):
        rcx_artifacts.checked_rcx_outputs(output, expected, summary=published)


@pytest.fixture
def previous_rcx(tmp_path):
    published = tmp_path / "feature/rcx_summary.json"
    previous = tmp_path / "output/gcd_best.spef"
    published.parent.mkdir()
    previous.parent.mkdir()
    published.write_bytes(b"previous summary")
    previous.write_bytes(b"previous SPEF")
    return published, previous


def _assert_previous_rcx(published, previous):
    assert list(published.parent.iterdir()) == [published]
    assert list(previous.parent.iterdir()) == [previous]
    assert published.read_bytes() == b"previous summary"
    assert previous.read_bytes() == b"previous SPEF"


@pytest.mark.parametrize("damage", ["truncated", "magic", "json", "symlink", "missing", "extra"])
def test_invalid_rcx_set_fails_before_publication(staged_rcx, previous_rcx, monkeypatch, damage):
    workspace, step, staged = staged_rcx
    gzip_path = staged.parent / "gcd_worst.spef.gz"
    if damage == "truncated":
        gzip_path.write_bytes(gzip_path.read_bytes()[:-1])
    elif damage == "magic":
        gzip_path.write_bytes(b"XX" + gzip_path.read_bytes()[2:])
    elif damage == "json":
        staged.write_text("{")
    elif damage == "symlink":
        staged.unlink()
        staged.symlink_to("missing.json")
    elif damage == "missing":
        payload = json.loads(staged.read_text())
        payload["corners"].pop()
        staged.write_text(json.dumps(payload))
    elif damage == "extra":
        gzip_path.unlink()
    monkeypatch.setattr(rcx_artifacts, "link_or_copy_atomic", lambda *_: pytest.fail("published"))
    monkeypatch.setattr(
        rcx_artifacts, "read_checked_spef_header", lambda _: pytest.fail("legacy scan")
    )
    assert not rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
    _assert_previous_rcx(*previous_rcx)
    assert staged.exists() or staged.is_symlink()


def test_incomplete_summary_copy_restores_previous_rcx(staged_rcx, previous_rcx, monkeypatch):
    workspace, step, staged = staged_rcx

    def truncate_summary(source, target):
        if source != staged:
            pytest.fail("SPEF publication after failed summary copy")
        target.touch()

    monkeypatch.setattr(rcx_artifacts, "link_or_copy_atomic", truncate_summary)
    assert not rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
    _assert_previous_rcx(*previous_rcx)
    assert staged.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_rcx_copy_failure_rolls_back_summary_and_spefs(
    staged_rcx, previous_rcx, monkeypatch, legacy
):
    workspace, step, staged = staged_rcx
    published, previous = previous_rcx
    if legacy:
        staged.unlink()
    copy = rcx_artifacts.link_or_copy_atomic
    copied = []

    def fail_last_copy(source, target):
        if source.name == "gcd_worst.spef.gz":
            raise OSError(errno.ENOSPC, "No space left on device")
        copy(source, target)
        copied.append(target)

    monkeypatch.setattr(rcx_artifacts, "link_or_copy_atomic", fail_last_copy)
    assert not rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
    assert copied == ([previous] if legacy else [published, previous])
    _assert_previous_rcx(*previous_rcx)
    assert staged.exists() == (not legacy)


@pytest.mark.parametrize(
    "override",
    [
        {"schema_version": True},
        {"schema_version": 1.0},
        {"schema_version": 2},
        {"design": ""},
        {"design": "other"},
        {"corners": {}},
        {"corners": [None]},
        {"corner": ""},
        {"stem": "wrong"},
        {"file": "../gcd_best.spef"},
        {"file": "gcd_best.txt"},
        {"compressed": 0},
        {"compressed": True},
        {"size_bytes": True},
        {"size_bytes": 0},
        {"net_count": True},
        {"ground_capacitance_count": 1.5},
        {"coupling_capacitance_count": -1},
        {"resistance_count": None},
        {"ground_capacitance_ff": True},
        {"coupling_capacitance_ff": float("nan")},
        {"total_capacitance_ff": 1.1},
        {"total_resistance_ohm": float("inf")},
        {"total_resistance_ohm": -1},
    ],
)
def test_load_rcx_summary_rejects_invalid_fields(staged_rcx, override):
    _, _, staged = staged_rcx
    payload = json.loads(staged.read_text())
    target = payload if override.keys() & payload.keys() else payload["corners"][0]
    target.update(override)
    staged.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        spef_io.load_rcx_summary(staged)


@pytest.mark.parametrize("compressed", [False, True])
def test_load_rcx_summary_rejects_duplicate_logical_corner(staged_rcx, compressed):
    _, _, staged = staged_rcx
    payload = json.loads(staged.read_text())
    duplicate = payload["corners"][0].copy()
    if compressed:
        duplicate.update(file=duplicate["file"] + ".gz", compressed=True)
    payload["corners"].append(duplicate)
    staged.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="Duplicate"):
        spef_io.load_rcx_summary(staged)


def test_verify_spef_against_summary_rejects_missing_and_symlinked_files(staged_rcx):
    _, _, staged = staged_rcx
    entries = spef_io.load_rcx_summary(staged)
    path = staged.parent / "gcd_best.spef"
    original = path.rename(path.with_suffix(".orig"))
    with pytest.raises(ValueError):
        spef_io.verify_spef_against_summary(path, entries)
    path.symlink_to(original)
    with pytest.raises(ValueError):
        spef_io.verify_spef_against_summary(path, entries)


def test_copy_rcx_spef_outputs_publishes_to_step_output_dir(tmp_path):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    source_path = data_dir / "spef_writer" / "gcd_Cworst_125C.spef"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("*SPEF\n", encoding="utf-8")
    spef_outputs = [data_dir / source_path.name]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is True

    destination = output_dir / source_path.name
    assert destination.read_text(encoding="utf-8") == "*SPEF\n"
    assert not (data_dir / source_path.name).exists()
    assert step.output.spef is spef_outputs
    assert step.output.spef == [destination]


def test_copy_rcx_spef_outputs_fails_when_declared_spef_source_is_missing(tmp_path):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "present.spef").write_text("*SPEF\n", encoding="utf-8")
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=[output_dir / "missing.spef"]),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False
    assert not (output_dir / "missing.spef").exists()
    assert not (output_dir / "present.spef").exists()
    assert step.output.spef == [output_dir / "missing.spef"]


def test_copy_rcx_spef_outputs_fails_when_source_spef_is_zero_byte(tmp_path):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "empty.spef").write_text("", encoding="utf-8")
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=[output_dir / "empty.spef"]),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False
    assert not (output_dir / "empty.spef").exists()
    assert step.output.spef == [output_dir / "empty.spef"]


def test_copy_rcx_spef_outputs_fails_and_keeps_stale_destination_when_source_missing(tmp_path):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "good.spef").write_text("*SPEF\nfresh\n", encoding="utf-8")
    stale_destination = output_dir / "missing.spef"
    output_dir.mkdir(parents=True)
    stale_destination.write_text("*SPEF\nstale\n", encoding="utf-8")
    spef_outputs = [output_dir / "good.spef", stale_destination]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False

    assert stale_destination.read_text(encoding="utf-8") == "*SPEF\nstale\n"
    assert not (output_dir / "good.spef").exists()
    assert step.output.spef is spef_outputs
    assert step.output.spef == [output_dir / "good.spef", stale_destination]


def test_copy_rcx_spef_outputs_fails_without_partial_copy_when_one_source_is_empty(tmp_path):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "good.spef").write_text("*SPEF\n", encoding="utf-8")
    (spef_writer / "empty.spef").write_text("", encoding="utf-8")
    spef_outputs = [output_dir / "good.spef", output_dir / "empty.spef"]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False

    assert not (output_dir / "good.spef").exists()
    assert not (output_dir / "empty.spef").exists()
    assert step.output.spef is spef_outputs
    assert step.output.spef == [output_dir / "good.spef", output_dir / "empty.spef"]


@pytest.mark.parametrize("partial_content", ["", "*SPEF\ntrunc"])
def test_copy_rcx_spef_outputs_cleans_partial_publication_when_a_copy_fails(
    tmp_path, monkeypatch, partial_content
):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "a.spef").write_text("*SPEF\na\n", encoding="utf-8")
    (spef_writer / "b.spef").write_text("*SPEF\nb\n", encoding="utf-8")
    spef_outputs = [output_dir / "a.spef", output_dir / "b.spef"]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())
    real_copy2 = shutil.copy2

    def fail_second_copy(source, destination, **kwargs):
        destination = Path(destination)
        if destination.name == "b.spef":
            destination.write_text(partial_content, encoding="utf-8")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy2(source, destination, **kwargs)

    monkeypatch.setattr(rcx_artifacts, "link_or_copy_atomic", fail_second_copy)

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False

    assert not (output_dir / "a.spef").exists()
    assert not (output_dir / "b.spef").exists()
    assert step.output.spef is spef_outputs
    assert step.output.spef == [output_dir / "a.spef", output_dir / "b.spef"]


@pytest.mark.parametrize("second_write", ["zero-byte", "skipped"])
def test_copy_rcx_spef_outputs_cleans_partial_publication_when_validation_fails(
    tmp_path, monkeypatch, second_write
):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "a.spef").write_text("*SPEF\na\n", encoding="utf-8")
    (spef_writer / "b.spef").write_text("*SPEF\nb\n", encoding="utf-8")
    spef_outputs = [output_dir / "a.spef", output_dir / "b.spef"]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    def copy_with_invalid_second(source, destination, **_kwargs):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.name == "b.spef" and second_write == "zero-byte":
            destination.write_text("", encoding="utf-8")
        elif destination.name == "a.spef":
            destination.write_text("*SPEF\na\n", encoding="utf-8")

    monkeypatch.setattr(rcx_artifacts, "link_or_copy_atomic", copy_with_invalid_second)

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False

    assert not (output_dir / "a.spef").exists()
    assert not (output_dir / "b.spef").exists()
    assert step.output.spef is spef_outputs
    assert step.output.spef == [output_dir / "a.spef", output_dir / "b.spef"]


def test_copy_rcx_spef_outputs_restores_previous_spef_when_a_later_copy_fails(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "a.spef").write_text("*SPEF\nfresh a\n", encoding="utf-8")
    (spef_writer / "b.spef").write_text("*SPEF\nfresh b\n", encoding="utf-8")
    output_dir.mkdir(parents=True)
    previous_a = output_dir / "a.spef"
    previous_a.write_text("*SPEF\nprevious a\n", encoding="utf-8")
    spef_outputs = [output_dir / "a.spef", output_dir / "b.spef"]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())
    real_copy2 = shutil.copy2

    def fail_second_copy(source, destination, **kwargs):
        destination = Path(destination)
        if destination.name == "b.spef":
            destination.write_text("*SPEF\ntrunc", encoding="utf-8")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy2(source, destination, **kwargs)

    monkeypatch.setattr(rcx_artifacts, "link_or_copy_atomic", fail_second_copy)

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is False

    assert previous_a.read_text(encoding="utf-8") == "*SPEF\nprevious a\n"
    assert not (output_dir / "b.spef").exists()
    assert list(output_dir.iterdir()) == [previous_a]
    assert step.output.spef is spef_outputs
    assert step.output.spef == [output_dir / "a.spef", output_dir / "b.spef"]


def test_copy_rcx_spef_outputs_removes_backups_after_successful_republish(tmp_path):
    data_dir = tmp_path / "rcx_ecc" / "data"
    output_dir = tmp_path / "rcx_ecc" / "output"
    spef_writer = data_dir / "spef_writer"
    spef_writer.mkdir(parents=True)
    (spef_writer / "a.spef").write_text("*SPEF\nfresh a\n", encoding="utf-8")
    (spef_writer / "b.spef").write_text("*SPEF\nfresh b\n", encoding="utf-8")
    output_dir.mkdir(parents=True)
    (output_dir / "a.spef").write_text("*SPEF\nprevious a\n", encoding="utf-8")
    (output_dir / "b.spef").write_text("*SPEF\nprevious b\n", encoding="utf-8")
    spef_outputs = [output_dir / "a.spef", output_dir / "b.spef"]
    step = EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=data_dir),
        output=EccOutput(dir=output_dir, spef=spef_outputs),
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step) is True

    assert (output_dir / "a.spef").read_text(encoding="utf-8") == "*SPEF\nfresh a\n"
    assert (output_dir / "b.spef").read_text(encoding="utf-8") == "*SPEF\nfresh b\n"
    assert sorted(path.name for path in output_dir.iterdir()) == ["a.spef", "b.spef"]
    assert step.output.spef is spef_outputs
    assert step.output.spef == [output_dir / "a.spef", output_dir / "b.spef"]


def test_resolve_rcx_dirs_anchors_step_directories_at_the_workspace(tmp_path):
    workspace = Workspace(directory=tmp_path)
    step = EccStep(
        name=StepEnum.RCX.value,
        tool="ecc",
        data=EccData(dir=Path("/rcx_ecc/data")),
        output=EccOutput(dir=Path("/rcx_ecc/output")),
    )

    data_dir, output_dir = rcx_artifacts.resolve_rcx_dirs(workspace, step)

    assert data_dir == tmp_path / "rcx_ecc" / "data"
    assert output_dir == tmp_path / "rcx_ecc" / "output"
    assert rcx_artifacts.published_rcx_summary_path(workspace, step) == (
        tmp_path / "rcx_ecc/feature/rcx_summary.json"
    )
    step.feature.dir = Path("/rcx_ecc/custom_feature")
    assert rcx_artifacts.published_rcx_summary_path(workspace, step) == (
        tmp_path / "rcx_ecc/custom_feature/rcx_summary.json"
    )


def test_resolve_rcx_dirs_keeps_the_legacy_lowercase_prefix(tmp_path):
    workspace = Workspace(directory=tmp_path)
    step = EccStep(
        name=StepEnum.RCX.value,
        tool="ecc",
        data=EccData(dir=Path("/rcx_ecc/data")),
        output=EccOutput(dir=Path("/rcx_ecc/output")),
    )

    data_dir, output_dir = rcx_artifacts.resolve_rcx_dirs(workspace, step)

    assert data_dir == tmp_path / "rcx_ecc" / "data"
    assert output_dir == tmp_path / "rcx_ecc" / "output"


def test_rcx_switches_compression_and_rejects_ambiguous_corners(tmp_path):
    from chipcompiler.data.step.spef import read_spef_text

    data = tmp_path / "data"
    out = tmp_path / "output"
    writer = data / "spef_writer"
    writer.mkdir(parents=True)
    plain = writer / "top_TYPICAL_25C.spef"
    zipped = plain.with_suffix(".spef.gz")
    step = EccStep(
        name="rcx", data=EccData(dir=data), output=EccOutput(dir=out, spef=[out / plain.name])
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())
    for path in [plain, zipped, plain]:
        rcx_artifacts.wipe_stale_spef_artifacts(data)
        assert list(writer.iterdir()) == []
        payload = b"*SPEF\n"
        path.write_bytes(gzip.compress(payload) if path == zipped else payload)
        assert rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
        assert list(out.iterdir()) == step.output.spef == [out / path.name]
        with read_spef_text(out / path.name) as stream:
            assert stream.read() == payload.decode()
    zipped.write_bytes(b"bad")
    assert not rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
    assert list(out.iterdir()) == [out / plain.name]


@pytest.mark.parametrize(
    "payload",
    [
        gzip.compress(b""),
        gzip.compress(b"*SPEF\n" + b"x" * 20000)[:-4],
        gzip.compress(b"*SPEF\n")[:-8] + b"\0" * 8,
        b"\x1f\x8b\x08" + b"\x00" * 7 + b"\x07",
        gzip.compress(b"*SPEF\n" + b"x" * 20000 + b"\xff"),
    ],
    ids=["empty", "truncated-footer", "bad-crc", "bad-deflate", "bad-utf8"],
)
def test_invalid_compressed_rcx_corner_keeps_previous_outputs(tmp_path, payload):
    data = tmp_path / "data"
    writer = data / "spef_writer"
    writer.mkdir(parents=True)
    out = tmp_path / "output"
    out.mkdir()
    published = [out / "a.spef", out / "b.spef"]
    for path in published:
        path.write_bytes(b"*SPEF\nprevious")
    (writer / "a.spef.gz").write_bytes(gzip.compress(b"*SPEF\nfresh"))
    (writer / "b.spef.gz").write_bytes(payload)
    step = EccStep(
        name="rcx", data=EccData(dir=data), output=EccOutput(dir=out, spef=published.copy())
    )
    workspace = Workspace(directory=tmp_path, logger=FakeLogger())

    assert not rcx_artifacts.copy_rcx_spef_outputs(workspace, step)
    assert step.output.spef == published
    assert {p: p.read_bytes() for p in out.iterdir()} == {p: b"*SPEF\nprevious" for p in published}


def test_publication_keeps_declared_corner_order_across_compression(tmp_path):
    data = tmp_path / "data"
    writer = data / "spef_writer"
    writer.mkdir(parents=True)
    out = tmp_path / "rcx_ecc/output"
    names = ["chip_worst_125C.spef", "chip_best_25C.spef"]
    for name in names:
        (writer / f"{name}.gz").write_bytes(gzip.compress(b"*SPEF\n"))
    step = EccStep(
        name="rcx",
        data=EccData(dir=data),
        output=EccOutput(dir=Path("/rcx_ecc/output"), spef=[data / name for name in names]),
    )
    assert rcx_artifacts.copy_rcx_spef_outputs(Workspace(directory=tmp_path), step)
    assert step.output.spef == [out / f"{name}.gz" for name in names]
    assert step.output.dir == out


@pytest.mark.parametrize("fault", ["stale", "duplicate", "extra", "truncated", "undeclared"])
def test_rcx_signoff_rejects_inconsistent_publications(tmp_path, fault):
    from chipcompiler.tools.ecc.signoff_checklist import _step_artifact_items

    out = tmp_path / "output"
    out.mkdir()
    published = out / "chip_best_25C.spef.gz"
    data = gzip.compress(b"*SPEF\n")
    if fault != "stale":
        published.write_bytes(data[:-1] if fault == "truncated" else data)
    if fault in ("duplicate", "stale"):
        published.with_suffix("").write_bytes(b"*SPEF\n")
    if fault == "extra":
        (out / "chip_worst_125C.spef").write_bytes(b"*SPEF\n")
    paths = [] if fault == "undeclared" else [published]
    step = EccStep(name="rcx", output=EccOutput(dir=out, spef=paths))
    (item,) = _step_artifact_items(Workspace(directory=tmp_path), step)
    assert item["state"] == "failed"


def test_rcx_signoff_resolves_legacy_compressed_output_without_directory(tmp_path):
    from chipcompiler.tools.ecc.signoff_checklist import _step_artifact_items

    published = tmp_path / "chip_best_25C.spef.gz"
    published.write_bytes(gzip.compress(b"*SPEF\n"))
    step = EccStep(name="rcx", output=EccOutput(spef=[published.with_suffix("")]))
    (item,) = _step_artifact_items(Workspace(directory=tmp_path), step)
    assert (item["state"], item["evidence"]) == (
        "pass",
        [{"kind": "output", "path": published.name}],
    )
    step.output.spef[:] = [published]
    published.unlink()
    published.with_suffix("").write_bytes(b"obsolete")
    (item,) = _step_artifact_items(Workspace(directory=tmp_path), step)
    assert item["state"] == "failed"


def test_execution_config_keeps_symlink_relative_inputs_and_output(tmp_path):
    from chipcompiler.utility import json_read_strict, json_write

    template = tmp_path / "shared.json"
    assert json_write(template, {"output": "data", "corners": [{"process_file": "tech.rc"}]})
    config = tmp_path / "run/config.json"
    config.parent.mkdir()
    config.symlink_to(template)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    copied = rcx_artifacts.execution_rcx_config(config, scratch, compress=True)
    assert json_read_strict(copied) == {
        "compress_spef": True,
        "output": str(config.parent / "data"),
        "corners": [{"process_file": str(config.parent / "tech.rc")}],
    }


@pytest.mark.parametrize("has_plan", [False, True])
def test_rcx_signoff_recovers_exact_outputs_from_successful_response(tmp_path, has_plan):
    from chipcompiler.tools.ecc.signoff_checklist import _step_artifact_items
    from test.flow_fixture import publish_response

    out = tmp_path / "rcx_ecc/output"
    out.mkdir(parents=True)
    published = out / "chip_best_25C.spef.gz"
    published.write_bytes(gzip.compress(b"*SPEF\n"))
    publish_response(tmp_path, "rcx_ecc", spefs=[published.name])
    plan = [out.parent / "data" / published.stem] if has_plan else []
    step = EccStep(name="rcx", output=EccOutput(dir=out, spef=plan))
    published.with_suffix("").write_bytes(b"obsolete")
    (item,) = _step_artifact_items(Workspace(directory=tmp_path), step)
    assert (item["state"], item["evidence"]) == (
        "pass",
        [{"kind": "output", "path": "rcx_ecc/output/chip_best_25C.spef.gz"}],
    )
    published.unlink()
    (item,) = _step_artifact_items(Workspace(directory=tmp_path), step)
    assert item["state"] == "failed"
