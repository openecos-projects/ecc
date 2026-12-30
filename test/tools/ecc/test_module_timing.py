#!/usr/bin/env python

import gzip
import shutil
from pathlib import Path

import pytest

from chipcompiler.tools.ecc.module import ECCToolsModule


class FakeStaEcc:
    def __init__(self):
        self.calls = []
        self.text_report_filenames = (
            "qor_summary.rpt",
            "timing_max_in2out.rpt",
            "timing_max_in2reg.rpt",
            "timing_max_reg2out.rpt",
            "timing_max_reg2reg.rpt",
            "timing_min_in2out.rpt",
            "timing_min_in2reg.rpt",
            "timing_min_reg2out.rpt",
            "timing_min_reg2reg.rpt",
        )
        self.structured_timing_filenames = (
            "qor_summary.json",
            "timing_paths.json",
        )
        self.emit_sdf = True

    def lib_init(self, **kwargs):
        self.calls.append(("lib_init", kwargs))
        return True

    def sdc_init(self, sdc_path):
        self.calls.append(("sdc_init", sdc_path))
        return True

    def spef_init(self, spef_path):
        self.calls.append(("spef_init", spef_path))
        if spef_path and Path(spef_path).is_file():
            resolved = Path(spef_path)
            self.spef_payloads = getattr(self, "spef_payloads", [])
            self.spef_payloads.append((resolved, resolved.read_text(encoding="utf-8")))
        return True

    def init_sta(self, **kwargs) -> bool:
        self.calls.append(("init_sta", kwargs))
        # iSTA wipes the temp directory on init, like DataManager::input does.
        shutil.rmtree(kwargs["config_dict"]["-temp_directory_path"], ignore_errors=True)
        return True

    def run_sta(self):
        self.calls.append(("run_sta", (), {}))
        config_dict = None
        for call in reversed(self.calls):
            if len(call) == 2 and call[0] == "init_sta":
                config_dict = call[1]["config_dict"]
                break
        assert config_dict is not None
        report_dir = Path(config_dict["-temp_directory_path"]) / "timing_reporter"
        report_dir.mkdir(parents=True, exist_ok=True)
        if config_dict.get("-output_timing_reports") == "1":
            for filename in self.text_report_filenames:
                (report_dir / filename).write_text("report\n", encoding="utf-8")
        if config_dict.get("-output_timing_features") == "1":
            for filename in self.structured_timing_filenames:
                (report_dir / filename).write_text("{}\n", encoding="utf-8")
        if self.emit_sdf and config_dict["-output_sdf"] == "1":
            sdf_dir = Path(config_dict["-temp_directory_path"]) / "sdf_writer"
            sdf_dir.mkdir(parents=True, exist_ok=True)
            (sdf_dir / "gcd.sdf").write_text("(DELAYFILE\n)\n", encoding="utf-8")
        return True

    def prepare_timing_model(self):
        self.calls.append(("prepare_timing_model", (), {}))
        return True

    def destroy_sta(self):
        self.calls.append(("destroy_sta", (), {}))
        return True


def make_module() -> ECCToolsModule:
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeStaEcc()
    return module


class RejectingStaEcc(FakeStaEcc):
    """Model iSTA rejecting the SDC load before a session becomes ready."""

    def sdc_init(self, sdc_path):
        self.calls.append(("sdc_init", sdc_path))
        self.sdc_text = Path(sdc_path).read_text(encoding="utf-8")
        return True

    def init_sta(self, **kwargs) -> bool:
        self.calls.append(("init_sta", kwargs))
        return "unknown_sdc_command" not in self.sdc_text


@pytest.mark.parametrize("method", ["run_timing", "write_timing_model"])
def test_rejected_sdc_makes_initialization_raise(tmp_path, method):
    """A rejected SDC must not be reported as a successful STA run."""
    sdc = tmp_path / "design.sdc"
    sdc.write_text("set_load 0.4 [get_ports out]\nunknown_sdc_command\n", encoding="utf-8")

    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = RejectingStaEcc()
    arguments = {
        "sdc_path": sdc,
        "lib_paths": ["/pdk/lib.lib"],
        "config": Path("/ws/config/sta_ecc.json"),
    }
    if method == "run_timing":
        arguments.update(
            work_dir=tmp_path / "work",
            report_dir=tmp_path / "report",
            feature_dir=tmp_path / "feature",
        )
    else:
        arguments["output_lib_path"] = tmp_path / "out" / "gcd.lib"

    with pytest.raises(RuntimeError, match="initialization failed"):
        getattr(module, method)(**arguments)

    calls = [call[0] for call in module.ecc.calls]
    assert calls[-1] == "init_sta", calls
    assert "run_sta" not in calls and "extract_lib" not in calls, calls


def test_run_timing_splits_text_reports_and_structured_artifacts(tmp_path):
    module = make_module()
    report_dir = tmp_path / "report" / "MAX_125" / "RCworst"
    feature_dir = tmp_path / "feature" / "MAX_125" / "RCworst"

    module.run_timing(
        work_dir=tmp_path / "data" / "sta",
        report_dir=report_dir,
        feature_dir=feature_dir,
        output_modes=("structured", "report"),
        max_paths_per_analysis=7,
        max_paths=100,
        corner="MAX_125/RCworst",
    )

    assert sorted(path.name for path in report_dir.iterdir()) == sorted(
        ["gcd.sdf.gz", *module.ecc.text_report_filenames]
    )
    assert (feature_dir / "qor_summary.json").is_file()
    assert (feature_dir / "timing_paths.json").is_file()
    init_config = next(
        call[1] for call in module.ecc.calls if len(call) == 2 and call[0] == "init_sta"
    )
    assert init_config["config_dict"] == {
        "-temp_directory_path": str(tmp_path / "data" / "sta"),
        "-output_sdf": "1",
        "-output_timing_reports": "1",
        "-output_timing_features": "1",
        "-timing_path_limit": "7",
        "-max_paths": "100",
        "-timing_corner": "MAX_125/RCworst",
    }


def test_run_timing_accepts_qor_summary_without_timing_paths(tmp_path):
    module = make_module()
    module.ecc.structured_timing_filenames = ("qor_summary.json",)
    feature_dir = tmp_path / "feature" / "MAX_125" / "RCworst"

    module.run_timing(
        work_dir=tmp_path / "data" / "sta",
        feature_dir=feature_dir,
        output_modes=("structured",),
        corner="MAX_125/RCworst",
    )

    assert (feature_dir / "qor_summary.json").is_file()
    assert not (feature_dir / "timing_paths.json").exists()


def test_run_timing_allows_missing_power_report(tmp_path):
    module = make_module()
    report_dir = tmp_path / "report" / "post_synthesis"
    feature_dir = tmp_path / "feature" / "post_synthesis"
    report_dir.mkdir(parents=True)
    feature_dir.mkdir(parents=True)
    # Stale artifacts from a previous successful run: the failed rerun must
    # not leave any of them visible as current outputs. timing_max_in2out.rpt
    # is one of iSTA's per-path-type setup reports, and notes.txt is
    # not owned by run_timing and must survive.
    (report_dir / "qor_summary.rpt").write_text("stale\n", encoding="utf-8")
    (report_dir / "timing_max_in2out.rpt").write_text("stale\n", encoding="utf-8")
    (report_dir / "power.rpt").write_text("stale\n", encoding="utf-8")
    (report_dir / "gcd.sdf").write_text("stale\n", encoding="utf-8")
    (report_dir / "notes.txt").write_text("keep\n", encoding="utf-8")
    (feature_dir / "qor_summary.json").write_text("stale\n", encoding="utf-8")
    (feature_dir / "timing_paths.json").write_text("stale\n", encoding="utf-8")
    (feature_dir / "power_summary.json").write_text("stale\n", encoding="utf-8")
    (feature_dir / "power.rpt").write_text("stale\n", encoding="utf-8")

    module.run_timing(
        work_dir=tmp_path / "data" / "sta",
        report_dir=report_dir,
        feature_dir=feature_dir,
    )

    assert (report_dir / "notes.txt").read_text(encoding="utf-8") == "keep\n"
    assert not (report_dir / "power.rpt").exists()
    assert not (feature_dir / "power_summary.json").exists()
    assert not (feature_dir / "power.rpt").exists()


def test_run_timing_rejects_invalid_output_modes(tmp_path):
    module = make_module()

    with pytest.raises(ValueError, match="Unsupported STA output modes"):
        module.run_timing(
            work_dir=tmp_path / "data" / "sta",
            feature_dir=tmp_path / "feature",
            output_modes=("structured", "raw"),
        )

    assert module.ecc.calls == []


def test_run_timing_rejects_non_positive_max_paths(tmp_path):
    module = make_module()

    with pytest.raises(ValueError, match="STA max_paths must be a positive integer"):
        module.run_timing(
            work_dir=tmp_path / "data" / "sta",
            feature_dir=tmp_path / "feature",
            max_paths=0,
        )

    assert module.ecc.calls == []


def test_run_timing_publishes_sdf_alongside_text_reports(tmp_path):
    module = make_module()
    report_dir = tmp_path / "report" / "MAX_125" / "RCworst"

    module.run_timing(
        work_dir=tmp_path / "data" / "sta",
        report_dir=report_dir,
        output_modes=("report",),
        corner="MAX_125/RCworst",
    )

    assert sorted(path.name for path in report_dir.iterdir()) == [
        "gcd.sdf.gz",
        "qor_summary.rpt",
        "timing_max_in2out.rpt",
        "timing_max_in2reg.rpt",
        "timing_max_reg2out.rpt",
        "timing_max_reg2reg.rpt",
        "timing_min_in2out.rpt",
        "timing_min_in2reg.rpt",
        "timing_min_reg2out.rpt",
        "timing_min_reg2reg.rpt",
    ]


def test_disabling_sdf_on_rerun_replaces_timing_outputs_without_stale_delays(tmp_path):
    module = make_module()
    report = tmp_path / "report"
    feature = tmp_path / "feature"
    paths = {"work_dir": tmp_path / "work", "report_dir": report, "feature_dir": feature}
    module.run_timing(**paths)
    assert (report / "gcd.sdf.gz").is_file()
    (report / "gcd.sdf").touch()
    (report / "qor_summary.rpt").write_text("stale")
    (feature / "qor_summary.json").write_text("stale")

    module.run_timing(**paths, output_sdf=False)

    flags = [
        args["config_dict"]["-output_sdf"]
        for name, args, *_ in module.ecc.calls
        if name == "init_sta"
    ]
    assert flags == ["1", "0"]
    assert {path.name for path in report.iterdir()} == set(module.ecc.text_report_filenames)
    assert {path.name for path in feature.iterdir()} == set(module.ecc.structured_timing_filenames)
    assert (report / "qor_summary.rpt").read_text() == "report\n"
    assert (feature / "qor_summary.json").read_text() == "{}\n"


def test_run_timing_raises_when_sdf_missing(tmp_path):
    module = make_module()
    module.ecc.emit_sdf = False
    report_dir = tmp_path / "report" / "MAX_125" / "RCworst"

    with pytest.raises(FileNotFoundError, match="SDF"):
        module.run_timing(
            work_dir=tmp_path / "data" / "sta",
            report_dir=report_dir,
            output_modes=("report",),
            corner="MAX_125/RCworst",
        )

    assert not report_dir.exists()


def test_run_timing_structured_only_does_not_require_sdf(tmp_path):
    module = make_module()
    module.ecc.emit_sdf = False
    feature_dir = tmp_path / "feature" / "MAX_125" / "RCworst"

    module.run_timing(
        work_dir=tmp_path / "data" / "sta",
        feature_dir=feature_dir,
        output_modes=("structured",),
        corner="MAX_125/RCworst",
    )

    assert (feature_dir / "qor_summary.json").is_file()


def test_run_timing_removes_stale_sdf_when_rerun_fails(tmp_path):
    module = make_module()
    report_dir = tmp_path / "report" / "MAX_125" / "RCworst"

    module.run_timing(
        work_dir=tmp_path / "data" / "sta",
        report_dir=report_dir,
        output_modes=("report",),
        corner="MAX_125/RCworst",
    )
    assert (report_dir / "gcd.sdf.gz").is_file()

    module.ecc.emit_sdf = False
    with pytest.raises(FileNotFoundError, match="SDF"):
        module.run_timing(
            work_dir=tmp_path / "data" / "sta",
            report_dir=report_dir,
            output_modes=("report",),
            corner="MAX_125/RCworst",
        )

    assert not (report_dir / "gcd.sdf.gz").exists()


def test_run_timing_publishes_nothing_when_structured_artifact_missing(tmp_path):
    module = make_module()
    module.ecc.structured_timing_filenames = ("timing_paths.json",)
    report_dir = tmp_path / "report" / "MAX_125" / "RCworst"
    feature_dir = tmp_path / "feature" / "MAX_125" / "RCworst"

    with pytest.raises(FileNotFoundError, match="structured"):
        module.run_timing(
            work_dir=tmp_path / "data" / "sta",
            report_dir=report_dir,
            feature_dir=feature_dir,
            output_modes=("report", "structured"),
            corner="MAX_125/RCworst",
        )

    assert not report_dir.exists()
    assert not feature_dir.exists()


def test_run_timing_forwards_path_arguments(tmp_path):
    module = make_module()

    module.run_timing(
        config=Path("/ws/config/sta_ecc.json"),
        work_dir=tmp_path / "sta_work",
        report_dir=tmp_path / "sta_report",
        feature_dir=tmp_path / "sta_feature",
        lib_paths=[Path("/pdk/lib.lib")],
        min_lib_paths=["/macro/core_min.lib"],
        sdc_path=Path("/ws/design.sdc"),
        spef_path=Path("/ws/design.spef"),
        corner="MAX_125/RCworst",
    )

    assert module.ecc.calls == [
        ("lib_init", {"lib_paths": [Path("/pdk/lib.lib"), "/macro/core_min.lib"]}),
        ("sdc_init", Path("/ws/design.sdc")),
        ("spef_init", Path("/ws/design.spef")),
        (
            "init_sta",
            {
                "config": Path("/ws/config/sta_ecc.json"),
                "min_lib_paths": ["/macro/core_min.lib"],
                "config_dict": {
                    "-temp_directory_path": str(tmp_path / "sta_work"),
                    "-output_sdf": "1",
                    "-output_timing_reports": "1",
                    "-output_timing_features": "1",
                    "-timing_path_limit": "20",
                    "-max_paths": "1000",
                    "-timing_corner": "MAX_125/RCworst",
                },
            },
        ),
        ("run_sta", (), {}),
        ("destroy_sta", (), {}),
    ]


@pytest.mark.parametrize(
    ("inputs", "operation", "mode"),
    [
        ({}, "prepare_timing_model", "model_only"),
        ({"timing_mode": "complete"}, "run_sta", "complete"),
    ],
)
def test_place_timing_defaults_to_model_only_preparation(tmp_path, inputs, operation, mode):
    module = make_module()
    module._place_timing_active = False

    summary = module.prepare_place_timing(
        {"lib": ["/pdk/lib.lib"], "sdc": "/ws/design.sdc", "work_dir": str(tmp_path), **inputs}
    )

    assert [call[0] for call in module.ecc.calls][-1] == operation
    assert summary["mode"] == mode


def test_place_timing_gunzips_spef_gz_transiently_and_preserves_spef_path(tmp_path):
    module = make_module()
    module._place_timing_active = False
    spef_text = '*SPEF "IEEE 1481-1999"\n*DESIGN "gcd"\n'
    spef_gz = tmp_path / "inputs" / "gcd.spef.gz"
    spef_gz.parent.mkdir()
    with gzip.open(spef_gz, "wt", encoding="utf-8") as stream:
        stream.write(spef_text)
    work_dir = tmp_path / "result" / "native_sta"

    summary = module.prepare_place_timing(
        {
            "lib": ["/pdk/lib.lib"],
            "sdc": "/ws/design.sdc",
            "spef": str(spef_gz),
            "work_dir": str(work_dir),
            "timing_mode": "complete",
        }
    )
    refreshed = module.refresh_place_timing()

    assert summary == {
        "status": "ok",
        "mode": "complete",
        "lib_count": 1,
        "sdc_path": "/ws/design.sdc",
        "spef_path": str(spef_gz),
        "parasitics_initialization": "spef",
        "rcx": {"status": "skipped", "reason": "no_rcx_config"},
    }
    assert refreshed == summary
    assert len(module.ecc.spef_payloads) == 2
    for temp_path, payload in module.ecc.spef_payloads:
        assert payload == spef_text
        assert temp_path.is_relative_to(work_dir.parent)
        assert not temp_path.exists()
