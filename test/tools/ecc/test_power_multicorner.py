import json
import sys
import threading
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from chipcompiler.analysis.qor.power import read_sta_power_summary_json
from chipcompiler.data.artifacts.names import STA_POWER_REPORT_FILENAME, STA_POWER_SUMMARY_FILENAME
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccAnalysis, EccData, EccFeature, EccReport, EccStep
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import corner_runner, power_multicorner
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.power.publication import POWER_DATASET_COLUMNS, discard_power_artifacts
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from test.tools.ecc.power_fakes import (
    FakePowerModule,
    FakeSubFlow,
    power_workspace,
    spawned_power_worker,
    stub_power_pool,
)
from test.tools.ecc.sta_requests import sta_config

# (corner, temperature, rc, (internal mW, switching mW, leakage uW))
_CORNER_SPECS = [
    ("MAX", 125, "Cworst", (0.8, 1.4, 250.0)),
    ("WCL", -40, "RCworst", (0.7, 1.3, 15.0)),
    ("TYP", 25, "TYPICAL", (1.0, 2.0, 40.0)),
    ("MIN", -40, "Cbest", (1.3, 2.2, 30.0)),
    ("ML", 125, "RCbest", (1.5, 2.6, 900.0)),
]


def _format_power_report(internal_mw: float, switching_mw: float, leakage_uw: float) -> str:
    dynamic_mw = internal_mw + switching_mw
    return (
        f"Cell Internal Power  =    {internal_mw:.4f} mW\n"
        f"Net Switching Power  =    {switching_mw:.4f} mW\n"
        f"Total Dynamic Power  =    {dynamic_mw:.4f} mW\n"
        f"Cell Leakage Power   =    {leakage_uw:.4f} uW\n"
    )


class MultiCornerFakePowerModule(FakePowerModule):
    def __init__(self, report_by_spef: dict[str, str]):
        super().__init__()
        self.report_by_spef = report_by_spef
        self.current_spef = ""

    def init_pw(
        self,
        output_dir,
        lib_paths,
        sdc_path,
        spef_path,
        replay_geometry_dir="",
        *,
        reuse_liberty=False,
    ):
        self.current_spef = str(spef_path)
        return super().init_pw(
            output_dir,
            lib_paths,
            sdc_path,
            spef_path,
            replay_geometry_dir,
            reuse_liberty=reuse_liberty,
        )

    def run_pw(self, mode="average", *, window_ns=None):
        self.calls.append(("run_pw",))
        assert self.output_dir is not None
        power_report_dir = self.output_dir / "power_reporter"
        power_report_dir.mkdir(parents=True, exist_ok=True)
        (power_report_dir / STA_POWER_REPORT_FILENAME).write_text(
            self.report_by_spef[self.current_spef], encoding="utf-8"
        )
        header = "\t".join(POWER_DATASET_COLUMNS)
        power_dataset = power_report_dir / "power.tsv"
        power_dataset.write_text(
            f"# mode={mode}\n{header}\n0\t\t\tinst\tVDD\tVSS\t1.2\t0.4\t0.5\t0.1\n",
            encoding="utf-8",
        )
        return power_dataset


def _power_step(tmp_path) -> Any:
    step_dir = tmp_path / "power_analysis_ecc"
    analysis_dir = step_dir / "analysis"
    analysis_dir.mkdir(parents=True)
    step: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        directory=step_dir,
        data=EccData(
            dir=step_dir / "data",
            steps={StepEnum.POWER_ANALYSIS.value: step_dir / "data" / "pw"},
        ),
        feature=EccFeature(dir=step_dir / "feature"),
        report=EccReport(dir=step_dir / "report", step=step_dir / "report" / "power_analysis.rpt"),
        analysis=EccAnalysis(qor_metrics=analysis_dir / "qor_metrics.json"),
    )
    step.log.dir = step_dir / "log"
    return step


class _Case:
    def __init__(self, tmp_path, monkeypatch):
        self.step = _power_step(tmp_path)
        self.workspace, _lib, _sdc, _spef = power_workspace(tmp_path, monkeypatch)
        config_path = tmp_path / "config" / "sta_ecc.json"
        config_path.parent.mkdir(exist_ok=True)
        signoff: dict[str, list[str]] = {}
        for corner, _temp, rc, _figures in _CORNER_SPECS:
            signoff.setdefault(corner, []).append(rc)
        config = sta_config(signoff=[signoff], max_parallel_corners=1)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.workspace.config["sta"] = config_path
        generate_timing_scripts(self.workspace)
        self.items: list[dict] = []
        report_by_spef: dict[str, str] = {}
        for corner, temp, rc, figures in _CORNER_SPECS:
            lib_path = tmp_path / f"{corner}_{rc}.lib"
            spef_path = tmp_path / f"gcd_{rc}_{temp}C.spef"
            lib_path.write_text("lib\n", encoding="utf-8")
            spef_path.write_text("*SPEF\n", encoding="utf-8")
            report_by_spef[str(spef_path)] = _format_power_report(*figures)
            self.items.append(
                {
                    "corner": corner,
                    "temperature": temp,
                    "rcx_corner": rc,
                    "liberty_files": [str(lib_path)],
                    "spef_file": str(spef_path),
                }
            )
        self.module: Any = MultiCornerFakePowerModule(report_by_spef)
        self.subflows: list[FakeSubFlow] = []

        def new_subflow(**kwargs):
            self.subflows.append(FakeSubFlow(**kwargs))
            return self.subflows[-1]

        monkeypatch.setattr(ecc_runner, "collect_sta_signoff_items", lambda _w, _s: self.items)
        monkeypatch.setattr(ecc_runner, "EccSubFlow", new_subflow)
        monkeypatch.setattr(ecc_runner, "save_data", lambda **_kwargs: True)
        monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)
        self.step.input.def_ = tmp_path / "design.def"
        self.step.input.def_.touch()

    def run(self) -> bool:
        return ecc_runner.run_power_analysis(self.workspace, self.step, self.module)

    def published_files(self) -> list[Path]:
        return sorted(
            path
            for root in (self.step.report.dir, self.step.feature.dir)
            for path in Path(root).rglob("*")
            if path.is_file()
        )

    def seed_stale_outputs(self) -> list[Path]:
        stale = [
            self.step.report.step,
            self.step.report.dir / "OLD_25" / "RCworst" / STA_POWER_REPORT_FILENAME,
            self.step.feature.dir / "OLD_25" / "RCworst" / STA_POWER_SUMMARY_FILENAME,
            self.step.feature.dir / "power_analysis.step.json",
        ]
        for path in stale:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("stale", encoding="utf-8")
        return stale


def test_power_analysis_runs_multicorner_signoff_deduplicating_nominal(
    tmp_path, monkeypatch, capsys
):
    case = _Case(tmp_path, monkeypatch)
    step, workspace, module = case.step, case.workspace, case.module
    power_data_dir = step.data.steps[StepEnum.POWER_ANALYSIS.value]

    assert case.run() is True

    init_calls = [entry[1] for entry in module.calls if entry[0] == "init_pw"]
    assert (step.directory / "output" / "power.tsv.gz").is_file()
    assert not (power_data_dir / "power_reporter" / "power.tsv").exists()

    # Run nominal first on this module; publish the summaries in signoff order.
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[progress]")]
    assert lines[0] == "[progress] corners 0/5 completed (active: TYP_25/TYPICAL)"
    assert lines[1].startswith("[progress] corners 1/5 completed (latest: TYP_25/TYPICAL ")
    assert [line.split()[2] for line in lines] == [f"{n}/5" for i in range(5) for n in (i, i + 1)]
    assert module.calls[-1] == (
        "update_step_paths",
        {"output_dir": step.data.dir, "feature_dir": step.feature.dir},
    )
    assert [args["output_dir"] for args in init_calls] == [
        power_data_dir,
        step.data.dir / "pw_corners" / "MAX_125" / "Cworst",
        step.data.dir / "pw_corners" / "WCL_m40" / "RCworst",
        step.data.dir / "pw_corners" / "MIN_m40" / "Cbest",
        step.data.dir / "pw_corners" / "ML_125" / "RCbest",
    ]
    assert [args["sdc_path"] for args in init_calls] == [
        workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl",
        workspace.directory / "origin/post_CTS/MAX_125_Cworst.tcl",
        workspace.directory / "origin/post_CTS/WCL_m40_RCworst.tcl",
        workspace.directory / "origin/post_CTS/MIN_m40_Cbest.tcl",
        workspace.directory / "origin/post_CTS/ML_125_RCbest.tcl",
    ]

    # Nominal top-level report and summary stay at TYP/TYPICAL.
    assert step.report.step.read_text(encoding="utf-8") == _format_power_report(1.0, 2.0, 40.0)
    nominal_summary = read_sta_power_summary_json(step.feature.dir / STA_POWER_SUMMARY_FILENAME)
    assert nominal_summary is not None
    assert nominal_summary.internal_uw == 1000.0
    assert nominal_summary.leakage_uw == 40.0

    # Per-corner reports and summaries exist for every corner (including TYP_25/TYPICAL).
    for corner_dir in (
        "MAX_125/Cworst",
        "WCL_m40/RCworst",
        "TYP_25/TYPICAL",
        "MIN_m40/Cbest",
        "ML_125/RCbest",
    ):
        assert (step.report.dir / corner_dir / STA_POWER_REPORT_FILENAME).is_file()
        assert (
            read_sta_power_summary_json(step.feature.dir / corner_dir / STA_POWER_SUMMARY_FILENAME)
            is not None
        )

    power_step = json.loads(
        (step.feature.dir / "power_analysis.step.json").read_text(encoding="utf-8")
    )
    assert power_step["corner"] == "TYP"
    assert power_step["rc"] == "TYPICAL"
    assert power_step["temp"] == 25
    assert power_step["vcd_used"] is None
    assert power_step["power_summary"]["internal_uw"] == 1000.0
    assert [(c["corner"], c["rc"]) for c in power_step["corners"]] == [
        ("MAX", "Cworst"),
        ("WCL", "RCworst"),
        ("TYP", "TYPICAL"),
        ("MIN", "Cbest"),
        ("ML", "RCbest"),
    ]
    assert power_step["worst_case"] == {
        "max_total_power_mw": 5.0,
        "max_total_corner": "ML_125/RCbest",
        "max_leakage_power_mw": 0.9,
        "max_leakage_corner": "ML_125/RCbest",
        "max_internal_power_mw": 1.5,
        "max_switching_power_mw": 2.6,
    }


@pytest.mark.skipif(sys.platform != "linux", reason="Linux corner workers")
def test_parallel_power_reuses_workers_including_nominal(tmp_path, monkeypatch, capsys):
    case = _Case(tmp_path, monkeypatch)
    workers = 2
    monkeypatch.setenv("ECC_THREADS", "6")
    case.items[2]["liberty_files"] = case.items[0]["liberty_files"]
    case.step.output.dir = case.step.directory / "output"
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "1")
    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: workers)
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: 100000)
    monkeypatch.setattr(
        corner_runner, "_corner_pool_worker", partial(spawned_power_worker, workers)
    )
    assert case.run() is True
    markers = list(tmp_path.glob("*.started"))
    assert len(markers) == workers
    assert {path.stem for path in tmp_path.glob("*.closed")} == {p.stem for p in markers}
    assert sorted(
        json.loads(line) for p in markers for line in p.read_text().splitlines()
    ) == sorted(
        [
            item["spef_file"],
            str(case.step.output.dir / "geometry/power") if item["corner"] == "TYP" else "",
        ]
        for item in case.items
    )
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[progress]")]
    assert [line.split()[2] for line in lines] == [f"{n}/5" for n in range(6)]
    assert any("latest: TYP_25/TYPICAL " in line for line in lines)
    assert not any(call[0] == "init_pw" for call in case.module.calls)
    assert (case.step.output.dir / "power.tsv.gz").is_file()
    nominal_dir = case.step.data.steps[StepEnum.POWER_ANALYSIS.value]
    assert not (nominal_dir / "power_reporter/power.tsv").exists()
    assert (case.step.data.dir / "pw_corners/MAX_125/Cworst/power_reporter/power.tsv").is_file()
    assert sorted(p.name for p in case.step.log.dir.glob("*.log")) == [
        "pw-corner-MAX_125_Cworst.log",
        "pw-corner-MIN_m40_Cbest.log",
        "pw-corner-ML_125_RCbest.log",
        "pw-corner-TYP_25_TYPICAL.log",
        "pw-corner-WCL_m40_RCworst.log",
    ]


@pytest.mark.parametrize("edited", [False, True])
def test_parallel_power_workers_reuse_current_eccdb(tmp_path, monkeypatch, edited):
    case = _Case(tmp_path, monkeypatch)
    source = tmp_path / "input.edb"
    source.write_bytes(b"current ECCDB")
    case.step.input.db = source
    case.module.loaded_from_bundle = lambda path: path == source and not edited
    case.module.save_data = Mock(side_effect=lambda path, **_: path.write_bytes(b"edited"))
    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: 3)

    def run(spec, handler, jobs, workers, check):
        assert workers == 3 and len(jobs) == 5
        assert not spec.netlist_only
        if edited:
            assert spec.bundle_path.read_bytes() == b"edited"
            case.module.save_data.assert_called_once_with(spec.bundle_path, codec="none")
        else:
            assert spec.bundle_path == source
            case.module.save_data.assert_not_called()
        check()
        return [handler(case.module, job) for job in jobs]

    monkeypatch.setattr(power_multicorner, "run_corner_pool", run)
    assert case.run()
    assert source.read_bytes() == b"current ECCDB"


def test_single_nominal_runs_in_process_even_with_worker_budget(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.items[:] = [case.items[2]]
    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: 3)
    monkeypatch.setattr(
        power_multicorner, "run_power_corner_processes", lambda *_: pytest.fail("spawned")
    )
    assert case.run() is True
    assert [entry[0] for entry in case.module.calls].count("run_pw") == 1
    assert not (case.step.data.dir / "pw_corners").exists()


@pytest.mark.parametrize("index", [0, 2])
def test_duplicate_scenario_rejected_before_any_analysis(tmp_path, monkeypatch, index):
    case = _Case(tmp_path, monkeypatch)
    case.items.append(dict(case.items[index], temperature=100))
    assert case.run() is False
    assert not any(call[0] == "init_pw" for call in case.module.calls)
    assert case.subflows[0].updates[-1]["state"].name == "Imcomplete"


def test_duplicate_raw_power_destination_rejected_before_analysis(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.step.data.steps[StepEnum.POWER_ANALYSIS.value] = (
        case.step.data.dir / "pw_corners/MAX_125/Cworst"
    )
    assert case.run() is False
    assert not any(call[0] == "init_pw" for call in case.module.calls)


def test_normalized_corner_collision_rejected_before_analysis(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.items.append(dict(case.items[0], rcx_corner=" Cworst "))
    assert case.run() is False
    assert not any(call[0] == "init_pw" for call in case.module.calls)


@pytest.mark.parametrize(
    "single,stop_after", [(True, 0), (True, 1), (False, 0), (False, 1), (False, 3), (False, 5)]
)
def test_serial_cancellation_restores_step_paths_and_discards(
    tmp_path, monkeypatch, single, stop_after
):
    case = _Case(tmp_path, monkeypatch)
    if single:
        case.items[:] = [case.items[2]]

    def check(_workspace):
        if sum(call[0] == "destroy_pw" for call in case.module.calls) == stop_after:
            raise RuntimeError("cancelled")

    monkeypatch.setattr(power_multicorner, "check_cancelled", check)
    with pytest.raises(RuntimeError, match="cancelled"):
        case.run()
    assert case.published_files() == []
    assert case.module.calls.count(("destroy_pw",)) == stop_after
    assert case.module.calls[-1] == (
        "update_step_paths",
        {"output_dir": case.step.data.dir, "feature_dir": case.step.feature.dir},
    )


@pytest.mark.parametrize("missing", ["spef", "liberty", "sdc"])
def test_power_analysis_validates_last_corner_before_execution(tmp_path, monkeypatch, missing):
    case = _Case(tmp_path, monkeypatch)
    item = case.items[-1]
    if missing == "sdc":
        paths = [case.workspace.pdk.sdc] * (len(case.items) - 1) + [tmp_path / "missing.tcl"]
        monkeypatch.setattr(power_multicorner, "step_tcl_path", Mock(side_effect=paths))
    else:
        Path(item["spef_file"] if missing == "spef" else item["liberty_files"][0]).unlink()

    assert case.run() is False
    assert all(entry[0] != "init_pw" for entry in case.module.calls)


def test_corner_failure_publishes_nothing_and_removes_stale_outputs(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    stale = case.seed_stale_outputs()
    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: 2)

    def fail_on_last_corner(_spec, jobs, workers, check):
        assert [job.supervision for job in jobs] == [
            Corner("power", corner, rc, str(temp)) for corner, temp, rc, _ in _CORNER_SPECS
        ]
        check()
        for job in jobs[:-1]:
            power_multicorner._power_corner_worker(case.module, job)
        raise RuntimeError("Corner worker exited with -6")

    monkeypatch.setattr(power_multicorner, "run_power_corner_processes", fail_on_last_corner)

    with pytest.raises(RuntimeError, match="exited with -6"):
        case.run()
    assert case.published_files() == []
    assert not any(path.exists() for path in stale)
    assert not (case.step.data.dir / "pw_corners").exists()
    assert case.subflows[0].updates[-1]["state"].name == "Imcomplete"


def test_publication_failure_midway_discards_published_outputs(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    real_write = power_multicorner.write_power_summary
    writes = []

    def flaky_write(feature_dir, payload):
        writes.append(feature_dir)
        if len(writes) == 3:
            raise OSError("disk full")
        return real_write(feature_dir, payload)

    monkeypatch.setattr(power_multicorner, "write_power_summary", flaky_write)

    assert case.run() is False
    assert len(writes) == 3
    assert case.published_files() == []


def test_metric_save_failure_marks_incomplete_and_discards_outputs(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    monkeypatch.setattr(ecc_metrics, "save_step_metrics", lambda *_: False)

    assert case.run() is False
    assert case.published_files() == []
    last = case.subflows[0].updates[-1]
    assert last["step_name"] == EccSubFlowEnum.run_power_analysis.value
    assert last["state"].name == "Imcomplete"


def test_invalid_merged_step_artifact_marks_incomplete(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    monkeypatch.setattr(ecc_metrics, "read_power_step_summary_json", lambda _path: None)

    assert case.run() is False
    assert case.published_files() == []
    assert case.subflows[0].updates[-1]["state"].name == "Imcomplete"


def test_cancellation_stops_corner_run_and_discards_outputs(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.seed_stale_outputs()
    cancel = threading.Event()
    cancel.set()
    case.workspace._ecc_cancel_event = cancel  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError, match="cancelled"):
        case.run()
    assert case.published_files() == []
    assert all(entry[0] != "run_pw" for entry in case.module.calls)


def test_rerun_removes_stale_corner_directories_not_in_current_signoff(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    stale = case.seed_stale_outputs()
    case.items[:] = [item for item in case.items if item["corner"] in {"TYP", "ML"}]

    assert case.run() is True
    assert not (case.step.report.dir / "OLD_25").exists()
    assert not (case.step.feature.dir / "OLD_25").exists()
    assert stale[0].read_text(encoding="utf-8") != "stale"
    assert sorted(path.name for path in case.step.report.dir.iterdir()) == [
        "ML_125",
        "TYP_25",
        "power_analysis.rpt",
    ]


def test_discard_power_artifacts_clears_per_corner_trees_but_keeps_other_files(tmp_path):
    report_dir = tmp_path / "report"
    feature_dir = tmp_path / "feature"
    for root in (report_dir, feature_dir):
        (root / "GONE_25" / "RC").mkdir(parents=True)
        (root / "GONE_25" / "RC" / "x.json").write_text("old")
    (feature_dir / "other.json").write_text("keep")

    discard_power_artifacts(tmp_path / "data", feature_dir, report_dir=report_dir)

    assert list(report_dir.iterdir()) == []
    assert [path.name for path in feature_dir.iterdir()] == ["other.json"]


def test_serial_corner_failure_does_not_report_completion_or_publish(tmp_path, monkeypatch, capsys):
    case = _Case(tmp_path, monkeypatch)
    run = case.module.run_pw
    case.module.run_pw = (
        lambda: None if case.module.current_spef == case.items[0]["spef_file"] else run()
    )
    assert not case.run()
    assert case.module.calls.count(("destroy_pw",)) == 2
    assert case.module.calls[-1] == (
        "update_step_paths",
        {"output_dir": case.step.data.dir, "feature_dir": case.step.feature.dir},
    )
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[progress]")]
    assert lines[-1] == "[progress] corners 1/5 completed (active: MAX_125/Cworst)"
    assert not case.published_files()


def test_power_worker_failure_releases_native_state(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    stub_power_pool(monkeypatch, case.module)

    def fail():
        case.module.calls.append(("run_pw",))
        return None

    case.module.run_pw = fail
    with pytest.raises(RuntimeError, match="iPW"):
        case.run()
    assert case.module.calls[-2:] == [("run_pw",), ("destroy_pw",)]
