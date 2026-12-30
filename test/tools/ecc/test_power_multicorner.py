import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data import (
    EccAnalysis,
    EccData,
    EccFeature,
    EccReport,
    EccStep,
    StepEnum,
)
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import corner_runner, power_multicorner
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.power_artifacts import discard_power_artifacts
from chipcompiler.tools.ecc.sta_qor import (
    STA_POWER_REPORT_FILENAME,
    STA_POWER_SUMMARY_FILENAME,
    read_sta_power_summary_json,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from test.tools.ecc.power_fakes import (
    FakePowerModule,
    FakeSubFlow,
    inline_corner_runner,
    power_workspace,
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
        thread_number=None,
    ):
        self.current_spef = str(spef_path)
        return super().init_pw(
            output_dir,
            lib_paths,
            sdc_path,
            spef_path,
            replay_geometry_dir,
            thread_number=thread_number,
        )

    def run_pw(self, mode="average", *, window_ns=None):
        from chipcompiler.tools.ecc.power_artifacts import POWER_DATASET_COLUMNS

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
        config = sta_config(signoff=[signoff])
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
        monkeypatch.setattr(
            ecc_runner, "run_power_corner_processes", inline_corner_runner(self.module)
        )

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


def test_power_analysis_runs_multicorner_signoff_deduplicating_nominal(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    step, workspace, module = case.step, case.workspace, case.module
    power_data_dir = step.data.steps[StepEnum.POWER_ANALYSIS.value]

    assert case.run() is True

    init_calls = [entry[1] for entry in module.calls if entry[0] == "init_pw"]
    assert len(init_calls) == 5
    # Nominal TYP/TYPICAL runs first into data/pw and is not re-run.
    assert init_calls[0]["output_dir"] == power_data_dir
    assert init_calls[0]["sdc_path"] == workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl"
    assert (step.directory / "output" / "power.tsv.gz").is_file()
    assert not (power_data_dir / "power_reporter" / "power.tsv").exists()

    # Non-nominal corners run into data/pw_corners/<corner>_<temp>/<rc> with per-corner SDCs.
    assert [call_args["output_dir"] for call_args in init_calls[1:]] == [
        step.data.dir / "pw_corners" / "MAX_125" / "Cworst",
        step.data.dir / "pw_corners" / "WCL_m40" / "RCworst",
        step.data.dir / "pw_corners" / "MIN_m40" / "Cbest",
        step.data.dir / "pw_corners" / "ML_125" / "RCbest",
    ]
    assert [call_args["sdc_path"] for call_args in init_calls[1:]] == [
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


def test_power_analysis_dispatches_extra_corners_to_the_shared_runner(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("ECC_THREADS", "8")
    case = _Case(tmp_path, monkeypatch)
    dispatched: list[dict] = []
    inline = inline_corner_runner(case.module)

    def run_corners(target, tasks, workers, check, *, completed_offset, total_corners):
        assert target is power_multicorner._power_corner_worker
        assert (completed_offset, total_corners) == (1, 5)
        check()
        assert workers == len(tasks) == 4
        for db_config, snapshot, job, log_path in tasks:
            assert job["corner_label"] == "/".join(job["output_dir"].parts[-2:])
            dispatched.append(
                {
                    "db_config": db_config,
                    "snapshot_exists": Path(snapshot).is_file(),
                    "output_dir": job["output_dir"],
                    "work_dir": job["work_dir"].is_dir(),
                    "log_path": log_path,
                }
            )
        inline(tasks, workers, check)

    monkeypatch.setattr(
        ecc_runner, "run_power_corner_processes", power_multicorner.run_power_corner_processes
    )
    monkeypatch.setattr(power_multicorner, "run_corner_processes", run_corners)

    assert case.run() is True
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[progress]")]
    assert lines[0] == "[progress] corners 0/5 completed (active: TYP_25/TYPICAL)"
    assert lines[1].startswith("[progress] corners 1/5 completed (latest: TYP_25/TYPICAL ")
    assert [entry["output_dir"].parts[-2:] for entry in dispatched] == [
        ("MAX_125", "Cworst"),
        ("WCL_m40", "RCworst"),
        ("MIN_m40", "Cbest"),
        ("ML_125", "RCbest"),
    ]
    assert all(entry["snapshot_exists"] and entry["work_dir"] for entry in dispatched)
    assert dispatched[-1]["log_path"] == case.step.log.dir / "pw-corner-ML_125_RCbest.log"
    # The database snapshot is staged in a temporary directory that does not outlive the run.
    assert not list(case.step.data.dir.glob("agent-pw-*"))


def test_parallel_power_workers_reuse_only_the_current_eccdb_and_share_threads(
    tmp_path, monkeypatch
):
    case = _Case(tmp_path, monkeypatch)
    source = tmp_path / "input.edb"
    source.write_bytes(b"current ECCDB")
    case.step.input.db = source
    case.module.loaded_from_bundle = lambda path: path == source
    case.module.save_data = lambda *_: pytest.fail("unnecessary database export")
    monkeypatch.setenv("ECC_THREADS", "6")
    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: 3)
    inline = inline_corner_runner(case.module)

    def run_corners(tasks, workers, check):
        assert workers == 3 and len(tasks) == 4
        for _, snapshot, job, _ in tasks:
            assert snapshot.read_bytes() == source.read_bytes()
            assert job["thread_number"] == 2
        inline(tasks, workers, check)

    monkeypatch.setattr(ecc_runner, "run_power_corner_processes", run_corners)
    assert case.run()
    assert source.read_bytes() == b"current ECCDB"


def test_power_analysis_without_extra_corners_skips_snapshot(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.items[:] = [item for item in case.items if item["corner"] == "TYP"]
    calls: list[list] = []
    monkeypatch.setattr(
        ecc_runner, "run_power_corner_processes", lambda tasks, *_: calls.append(tasks)
    )

    assert case.run() is True
    assert calls == [[]]
    assert not (case.step.data.dir / "pw_corners").exists()


def test_power_analysis_fails_closed_when_any_signoff_corner_spef_is_missing(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    Path(case.items[-1]["spef_file"]).unlink()

    assert case.run() is False
    assert all(entry[0] != "init_pw" for entry in case.module.calls)


def test_corner_failure_publishes_nothing_and_removes_stale_outputs(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    stale = case.seed_stale_outputs()
    inline = inline_corner_runner(case.module)

    def fail_on_last_corner(tasks, workers, check):
        inline(tasks[:-1], workers, check)
        raise RuntimeError("Corner worker exited with -6")

    monkeypatch.setattr(ecc_runner, "run_power_corner_processes", fail_on_last_corner)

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


def _worker_module(monkeypatch, *, run_ok: bool) -> list[str]:
    events: list[str] = []
    module = SimpleNamespace(
        install_crash_handler=lambda *_: True,
        init_config=lambda *_: events.append("init_config"),
        load_data=lambda *_: True,
        init_pw=lambda **kwargs: events.append(f"init_pw:{kwargs['output_dir']}") or True,
        run_pw=lambda: events.append("run_pw") or (Path("power.tsv") if run_ok else None),
        destroy_pw=lambda: events.append("destroy_pw"),
        close=lambda: events.append("close"),
    )
    monkeypatch.setattr(corner_runner, "arm_parent_death_signal", lambda: None)
    monkeypatch.setattr(corner_runner, "redirect_stdio_to_file", lambda *_: None)
    monkeypatch.setattr(corner_runner, "ECCToolsModule", lambda: module)
    return events


def _worker_job(tmp_path) -> dict:
    return {
        "work_dir": tmp_path / "work",
        "feature_dir": tmp_path / "feature",
        "output_dir": tmp_path / "out",
        "lib_paths": ["ml.lib"],
        "sdc_path": "ml.tcl",
        "spef_file": "ml.spef",
        "thread_number": 1,
    }


def test_power_worker_runs_ipw_on_the_loaded_snapshot_and_releases_it(tmp_path, monkeypatch):
    events = _worker_module(monkeypatch, run_ok=True)

    power_multicorner._power_corner_worker(
        "db.json", tmp_path / "snapshot", _worker_job(tmp_path), tmp_path / "pw.log"
    )

    assert events == ["init_config", f"init_pw:{tmp_path / 'out'}", "run_pw", "destroy_pw", "close"]


def test_power_worker_failure_raises_and_still_releases_native_state(tmp_path, monkeypatch):
    events = _worker_module(monkeypatch, run_ok=False)

    with pytest.raises(RuntimeError, match="iPW"):
        power_multicorner._power_corner_worker(
            "db.json", tmp_path / "snapshot", _worker_job(tmp_path), tmp_path / "pw.log"
        )
    assert events[-2:] == ["destroy_pw", "close"]
