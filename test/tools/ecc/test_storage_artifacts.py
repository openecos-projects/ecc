import gzip
from unittest.mock import Mock

import pytest

from chipcompiler.data import Workspace
from chipcompiler.replay.analysis import power
from chipcompiler.replay.reports import rcx
from chipcompiler.tools.ecc import rcx_artifacts
from chipcompiler.tools.ecc.artifact_resolvers import (
    resolve_antenna_repair_step,
    resolve_antenna_violations,
    resolve_drc_violations,
    resolve_lvs_detail,
    resolve_power_dataset,
    resolve_power_ploc,
)
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.lvs_artifacts import copy_lvs_outputs, wipe_stale_lvs_outputs
from chipcompiler.tools.ecc.power_artifacts import (
    POWER_DATASET_COLUMNS,
    discard_power_artifacts,
    publish_power_dataset,
)
from chipcompiler.tools.ecc.rcx_artifacts import copy_rcx_spef_outputs
from chipcompiler.tools.ecc.spef_io import (
    find_spef_files,
    read_spef_electrical_summary,
    resolve_corner_spef,
    supports_gzip_spef,
)
from chipcompiler.utility import json_read_strict


@pytest.mark.parametrize(
    ("resolve", "canonical", "legacy"),
    [
        (resolve_power_ploc, "output/power.ploc", "data/fp/pdn_generator/power.ploc"),
        (
            resolve_power_dataset,
            "output/power.tsv.gz",
            "data/pw/power_reporter/power.tsv",
        ),
        (
            resolve_antenna_repair_step,
            "feature/antenna_repair.step.json",
            "data/mj/antenna_repairer/antenna_repair.step.json",
        ),
        (
            resolve_antenna_violations,
            "feature/antenna_violations.json.gz",
            "data/mj/antenna_checker/antenna_violations.json",
        ),
        (
            resolve_drc_violations,
            "feature/drc_violations.json.gz",
            "data/drc_final/violation_map.json",
        ),
        (resolve_lvs_detail, "feature/lvs_detail.json.gz", "data/lvs/lvs_reporter/ilvs.json"),
    ],
)
def test_resolvers(tmp_path, resolve, canonical, legacy):
    for relative in [legacy, canonical]:
        path = tmp_path / relative
        path.parent.mkdir(parents=True)
        path.touch()
        assert resolve(tmp_path) == path


@pytest.mark.parametrize("compress", [True, False])
def test_power_dataset_publication_and_rerun(tmp_path, compress):
    source = tmp_path / "data/pw/power_reporter/power.tsv"
    source.parent.mkdir(parents=True)
    data = tmp_path / "data/pw"
    source.write_text("bad\nheader")
    with pytest.raises(ValueError):
        publish_power_dataset(source, tmp_path / "output", compress=compress)
    header = "\t".join(POWER_DATASET_COLUMNS)
    source.write_text(
        f"# mode=average\n{header}\n"
        "0\t\t\ta\tVDD\tVSS\t1.2\t0.2\t0.2\t0.1\n"
        "0\t\t\tb\tVDD\tVSS\t1.2\t0.1\t0.05\t0.05\n"
    )
    expected = power(source)
    target = publish_power_dataset(source, tmp_path / "output", compress=compress)
    assert not source.exists()
    assert resolve_power_dataset(tmp_path) == target
    assert resolve_power_dataset(tmp_path, accepted_path=target) == target
    assert power(target) == expected
    (tmp_path / "data/pw/power_reporter/power_1.tsv").write_text("stale")
    (tmp_path / "data/pw/power_reporter/power_peaks.tsv").write_text("stale")
    discard_power_artifacts(data, tmp_path / "feature")
    assert not target.exists() and not source.exists()
    assert not (tmp_path / "data/pw/power_reporter/power_1.tsv").exists()
    assert not (tmp_path / "data/pw/power_reporter/power_peaks.tsv").exists()


def test_lvs_detail_is_lossless_and_invalidated(tmp_path):
    ws = Workspace(directory=tmp_path)
    step = build_step(ws, "lvs", None, None)
    build_step_space(step)
    assert step.directory and step.feature.step
    raw = step.directory / "data/lvs/lvs_reporter/ilvs.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = b'{ "violations": [ {"type":"short","shapes":[]} ] }\n'
    raw.write_bytes(raw_bytes)
    assert copy_lvs_outputs(ws, step)
    assert not raw.exists()
    detail = step.directory / json_read_strict(step.feature.step)["detail_artifact"]
    assert gzip.decompress(detail.read_bytes()) == raw_bytes
    wipe_stale_lvs_outputs(step)
    assert not detail.exists()


def test_gzip_spef_publication_and_rejection(tmp_path, monkeypatch):
    ws = Workspace(directory=tmp_path)
    step = build_step(ws, "rcx", None, None)
    build_step_space(step)
    assert step.data.dir and step.output.dir
    directory = step.data.dir / "spef_writer"
    directory.mkdir()
    source = directory / "chip_TYPICAL_25C.spef.gz"
    source.write_bytes(
        gzip.compress(b'*SPEF "IEEE"\n*C_UNIT 1 PF\n*R_UNIT 1 OHM\n*D_NET n 1\n*END\n')
    )
    source_ino = source.stat().st_ino
    step.output.spef = [step.data.dir / source.stem]
    assert step.feature.dir
    stale_summary = step.feature.dir / "rcx_summary.json"
    stale_summary.write_text("previous run")
    verify = Mock(wraps=rcx_artifacts.verify_gzip_file)
    monkeypatch.setattr(rcx_artifacts, "verify_gzip_file", verify)
    assert copy_rcx_spef_outputs(ws, step)
    verify.assert_called_once_with(source)
    assert not stale_summary.exists()
    assert not (step.feature.dir / ".rcx_summary.json.prev").exists()
    published = resolve_corner_spef(step.output.dir, "chip", "TYPICAL", "25")
    assert not source.exists()
    assert published.stat().st_ino == source_ino
    assert step.output.spef == [published]
    assert rcx(published)[0]["label"] == "chip_TYPICAL_25C · SPEF extraction"
    summary = read_spef_electrical_summary(published)
    assert summary and summary["net_count"] == 1
    published.with_suffix("").touch()
    with pytest.raises(ValueError, match="duplicate"):
        find_spef_files(step.output.dir)
    assert find_spef_files(step.output.dir, accepted=(published,)) == [published]
    source.write_bytes(published.read_bytes()[:-3])
    assert read_spef_electrical_summary(source) is None
    assert not copy_rcx_spef_outputs(ws, step)
    assert read_spef_electrical_summary(published) == summary
    native = Mock()
    assert not supports_gzip_spef(object())
    native.supports_gzip_spef.return_value = True
    assert supports_gzip_spef(native)


@pytest.mark.parametrize("supported", [False, True])
def test_spef_reader_capability_and_corrupt_gzip(tmp_path, supported):
    from pathlib import Path

    from chipcompiler.tools.ecc.spef_io import init_spef

    data = b"*SPEF header\n"
    path = tmp_path / "chip.spef.gz"
    path.write_bytes(gzip.compress(data))
    seen = []

    class Native:
        def spef_init(self, name):
            seen.append(Path(name))
            return Path(name).read_bytes() == (path.read_bytes() if supported else data)

    class GzipNative(Native):
        def supports_gzip_spef(self):
            return True

    native = GzipNative() if supported else Native()
    assert init_spef(native, path, directory=tmp_path)
    assert seen[0].exists() == supported
    if not supported:
        path.write_bytes(path.read_bytes()[:-3])
        with pytest.raises(EOFError):
            init_spef(native, path, directory=tmp_path)


@pytest.mark.parametrize("supported", [False, True])
def test_execution_config_gates_gzip_and_preserves_process_paths(tmp_path, supported):
    from chipcompiler.tools.ecc.rcx_artifacts import execution_rcx_config
    from chipcompiler.utility import json_write

    path = tmp_path / "rcx.json"
    original = {
        "compress_spef": True,
        "output": "work",
        "mapping_file": "layers.map",
        "corners": [
            {
                "process_file": "tech.itf",
                "captab_file": "signoff.captab",
                "spef_file": "./TYP.spef",
            }
        ],
    }
    assert json_write(path, original)
    scratch = tmp_path / "work"
    scratch.mkdir()
    result = execution_rcx_config(path, scratch, compress=supported)
    expected = {
        "output": str(scratch),
        "mapping_file": str(tmp_path / "layers.map"),
        "corners": [
            {
                "process_file": str(tmp_path / "tech.itf"),
                "captab_file": str(tmp_path / "signoff.captab"),
            }
        ],
    }
    if supported:
        expected["compress_spef"] = True
    assert json_read_strict(result) == expected
    assert json_read_strict(path) == original

    if not supported:
        plain = tmp_path / "plain_rcx.json"
        plain_original = {
            "output": "work",
            "mapping_file": "layers.map",
            "corners": [
                {
                    "process_file": "tech.itf",
                    "captab_file": "signoff.captab",
                    "spef_file": "./TYP.spef",
                }
            ],
        }
        assert json_write(plain, plain_original)
        plain_result = execution_rcx_config(plain, scratch, compress=False)
        assert plain_result == scratch / "rcx_config.json"
        assert json_read_strict(plain_result) == expected
        assert json_read_strict(plain) == plain_original
