from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.inspection import env_probe
from chipcompiler.cli.inspection.env_probe import FAIL, PASS, ProbeResult


def _patch_probes(monkeypatch, results_by_component, *, slang_called=None):
    """Replace probe_environment with canned results keyed by component."""

    def fake(components, *, cfg=None, include_slang=True):
        selected = [results_by_component[c] for c in components]
        if slang_called is not None:
            slang_called.append(include_slang)
        return selected

    monkeypatch.setattr("chipcompiler.cli.inspection.env_probe.probe_environment", fake)


class TestDoctorCommand:
    def test_doctor_all_pass(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.ALL_COMPONENTS",
            ("yosys", "ecc-tools"),
        )
        _patch_probes(
            monkeypatch,
            {
                "yosys": ProbeResult(
                    "yosys",
                    PASS,
                    detail="yosys",
                    installed_at="2026-10-21T08:30:00+00:00",
                ),
                "ecc-tools": ProbeResult(
                    "ecc-tools",
                    PASS,
                    detail="ecc-tools-bin 1.0",
                    installed_at="2026-10-21T08:31:00+00:00",
                ),
            },
        )

        rc = cli_main.run(["doctor", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        summary = records[0]
        assert summary["doctor"] == "environment"
        assert summary["status"] == "ok"
        assert summary["checked"] == "2"
        assert summary["failed"] == "0"
        assert summary["attention"] == "0"
        assert summary["detail"].startswith("ecc ")
        assert summary["detail"].endswith("chipcompiler")
        assert summary["installed_at"].endswith("+00:00")
        by_component = {r["component"]: r for r in records[1:]}
        assert set(by_component) == {"yosys", "ecc-tools"}
        assert by_component["yosys"]["installed_at"] == "2026-10-21T08:30:00+00:00"
        assert by_component["ecc-tools"]["installed_at"] == "2026-10-21T08:31:00+00:00"

    def test_installed_at_for_path_uses_utc_filesystem_time(self, tmp_path):
        tool = tmp_path / "tool"
        tool.write_text("#!/bin/sh\n", encoding="utf-8")

        installed_at = env_probe.installed_at_for_path(tool)

        assert installed_at.endswith("+00:00")
        assert env_probe.installed_at_for_path(tmp_path / "missing") == ""

    def test_yosys_probe_reports_installed_at(self, tmp_path, monkeypatch):
        binary = tmp_path / "yosys"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.get_yosys_command",
            lambda: [str(binary)],
        )
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.get_yosys_runtime",
            lambda: ([str(binary)], {}),
        )
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.check_yosys_version",
            lambda *_a, **_k: (True, "0.70+16", ""),
        )

        result = env_probe.probe_yosys()

        assert result.status == PASS
        assert "0.70+16" in result.detail
        assert result.installed_at == env_probe.installed_at_for_path(binary)

    def test_yosys_probe_fails_when_yosys_version_too_old(self, tmp_path, monkeypatch):
        binary = tmp_path / "yosys"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.get_yosys_command",
            lambda: [str(binary)],
        )
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.get_yosys_runtime",
            lambda: ([str(binary)], {}),
        )
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.check_yosys_version",
            lambda *_a, **_k: (False, "0.66+1", "Yosys 0.66+1 is older than required >= 0.67."),
        )

        result = env_probe.probe_yosys()

        assert result.status == FAIL
        assert "0.66+1" in result.detail
        assert ">= 0.67" in result.remediation
        assert result.installed_at == env_probe.installed_at_for_path(binary)

    def test_yosys_probe_fails_when_version_unreadable(self, tmp_path, monkeypatch):
        binary = tmp_path / "yosys"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.get_yosys_command",
            lambda: [str(binary)],
        )
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.get_yosys_runtime",
            lambda: ([str(binary)], {}),
        )
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.check_yosys_version",
            lambda *_a, **_k: (False, None, "Could not determine Yosys version"),
        )

        result = env_probe.probe_yosys()

        assert result.status == FAIL
        assert result.detail == str(binary)
        assert "Could not determine Yosys version" in result.remediation
        assert result.installed_at == env_probe.installed_at_for_path(binary)

    def test_doctor_required_failure_exits_nonzero(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.ALL_COMPONENTS",
            ("yosys",),
        )
        _patch_probes(
            monkeypatch,
            {
                "yosys": ProbeResult("yosys", FAIL, remediation="install yosys"),
            },
        )

        rc = cli_main.run(["doctor", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 1
        assert records[0]["status"] == "failed"
        assert records[0]["failed"] == "1"
        assert records[0]["attention"] == "0"
        assert records[1]["remediation"] == "install yosys"

    def test_doctor_optional_failure_stays_zero(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.ALL_COMPONENTS",
            ("klayout",),
        )
        _patch_probes(
            monkeypatch,
            {
                "klayout": ProbeResult(
                    "klayout", FAIL, required=False, remediation="pip install klayout"
                ),
            },
        )

        rc = cli_main.run(["doctor", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        summary = records[0]
        assert summary["status"] == "attention"
        assert summary["failed"] == "0"  # optional failure never inflates `failed`
        assert summary["attention"] == "1"

    def test_doctor_sizer_failure_exits_nonzero(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.ALL_COMPONENTS",
            ("sizer",),
        )
        _patch_probes(
            monkeypatch,
            {"sizer": ProbeResult("sizer", FAIL, remediation="install sizer")},
        )

        rc = cli_main.run(["doctor", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 1
        assert records[0]["status"] == "failed"
        assert records[0]["failed"] == "1"
        assert records[1]["required"] == "true"

    def test_sizer_probe_is_required(self, monkeypatch):
        monkeypatch.setattr(
            "chipcompiler.tools.ecc_sizer.utility.is_sizer_runtime_exist",
            lambda: False,
        )

        result = env_probe.probe_sizer()

        assert result.status == FAIL
        assert result.required is True

    def test_sizer_probe_requires_binary_and_runtime(self, monkeypatch):
        monkeypatch.setattr("chipcompiler.tools.ecc_sizer.utility.is_eda_exist", lambda: False)
        monkeypatch.setattr(
            "chipcompiler.tools.ecc_sizer.utility.is_sizer_runtime_exist",
            lambda: True,
        )

        result = env_probe.probe_sizer()

        assert result.status == FAIL
        assert result.required is True

    def test_doctor_without_project_skips_pdk(self, tmp_path, capsys, monkeypatch, plain_records):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.ALL_COMPONENTS",
            ("pdk",),
        )
        _patch_probes(
            monkeypatch,
            {"pdk": ProbeResult("pdk", "skip", detail="no ecc.toml")},
        )

        rc = cli_main.run(["doctor", "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert records[1]["status"] == "skip"

    def test_doctor_real_pdk_failure_names_problem(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.ALL_COMPONENTS",
            ("pdk",),
        )
        real_probe_pdk = env_probe.probe_pdk

        def only_pdk(components, *, cfg=None, include_slang=True):
            return [real_probe_pdk(cfg)]

        monkeypatch.setattr("chipcompiler.cli.inspection.env_probe.probe_environment", only_pdk)
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: "PDK has no liberty files",
        )

        rc = cli_main.run(["doctor", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 1
        pdk_record = records[1]
        assert pdk_record["component"] == "pdk"
        assert pdk_record["status"] == "fail"
        assert pdk_record["remediation"] == "PDK has no liberty files"

    def test_doctor_skips_slang_when_yosys_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("chipcompiler.tools.yosys.utility.get_yosys_command", lambda: [])
        monkeypatch.setattr(
            "chipcompiler.tools.yosys.utility.check_slang_support",
            lambda *args, **kwargs: pytest.fail("must not run without yosys"),
        )

        result = env_probe.probe_yosys_slang()

        assert result.status == "skip"


class TestRunPreflight:
    def test_run_blocks_when_required_tool_missing(
        self, tmp_path, capsys, monkeypatch, create_cli_project, flow_mocks, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.probe_environment",
            lambda components, *, cfg=None, include_slang=True: [
                ProbeResult("yosys", FAIL, remediation="install yosys")
            ],
        )

        rc = cli_main.run(["run", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "env_not_ready"
        assert record["preset"] == "rtl2gds"
        assert record["doctor"].startswith("ecc doctor")
        assert flow_mocks.capture["create_kwargs"] is None

    def test_run_blocks_when_pdk_resource_is_missing(
        self, tmp_path, capsys, monkeypatch, create_cli_project, flow_mocks, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.project.run_preflight.pdk_issues_for_config",
            lambda cfg, step_names: [
                {
                    "component": "pdk-layermap",
                    "status": "fail",
                    "required": True,
                    "detail": "selected steps: filler",
                    "remediation": "set pdk.overrides.mapping_file",
                }
            ],
        )

        rc = cli_main.run(["run", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 1
        assert records[0]["error"] == "env_not_ready"
        assert records[1]["component"] == "pdk-layermap"
        assert records[1]["remediation"] == "set pdk.overrides.mapping_file"
        assert flow_mocks.capture["create_kwargs"] is None

    def test_run_probes_components_for_effective_preset(
        self, tmp_path, monkeypatch, create_cli_project, flow_mocks
    ):
        project_dir = create_cli_project()
        seen = {}
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.probe_components_for_preset",
            _capture_preset(seen),
        )

        rc = cli_main.run(["run", "--project", project_dir, "--preset", "syn_sta"])

        assert rc == 0
        assert seen["preset"] == "syn_sta"

    def test_preflight_components_mapping(self, monkeypatch):
        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_syn_sta_flow",
            lambda: [("synthesis", "yosys", "Unstart")],
        )
        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
            lambda *, skip=(), lec_engine=None: [
                ("synthesis", "yosys", "Unstart"),
                ("floorplan", "ecc", "Unstart"),
                ("placement", "dreamplace", "Unstart"),
                ("timing_optimization", "sizer", "Unstart"),
            ],
        )

        # The mapping derives components from the chain's own tools: a
        # Yosys-only stub chain needs Yosys, not an unconditional ecc-tools.
        assert env_probe.probe_components_for_preset("syn_sta") == ("yosys",)
        assert env_probe.probe_components_for_preset("routability_pnr") == (
            "ecc-tools",
            "dreamplace",
            "sizer",
        )
        assert env_probe.probe_components_for_preset("rtl2gds") == (
            "ecc-tools",
            "yosys",
            "dreamplace",
            "sizer",
        )

    def test_preflight_resolves_components_from_filtered_steps(
        self, tmp_path, create_cli_project, monkeypatch
    ):
        """Skipping a step removes its tool from the preflight probe set."""
        from chipcompiler.cli.command_handlers.project import _preflight_environment

        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
            lambda *, skip=(), lec_engine=None: [
                (step, tool, "Unstart")
                for step, tool, _state in [
                    ("synthesis", "yosys", "Unstart"),
                    ("diff_opt", "dreamplace", "Unstart"),
                    ("floorplan", "ecc", "Unstart"),
                    ("timing_optimization", "sizer", "Unstart"),
                ]
                if step not in set(skip)
            ],
        )
        seen = {}
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.probe_components_for_steps",
            lambda steps: seen.setdefault(
                "tools", tuple(sorted({tool for _step, tool, _state in steps}))
            ),
        )
        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.probe_environment",
            lambda components, **kwargs: [],
        )

        # No policy: the default skips diff_opt; no flow_config: probe the
        # preset filtered by that default.
        _preflight_environment("rtl2gds", None, None)
        assert seen["tools"] == ("ecc", "sizer", "yosys")

        # Skipping timing_optimization removes the sizer probe.
        seen.clear()
        _preflight_environment("rtl2gds", None, {"skip_steps": ["timing_optimization"]})
        assert "sizer" not in seen["tools"]

    def test_workspace_run_preflights_selected_steps(
        self, tmp_path, monkeypatch, create_cli_project, minimal_ics55_pdk_factory
    ):
        from types import SimpleNamespace

        from chipcompiler.data.workspace.layout import OutputPaths, StepInput
        from chipcompiler.engine import StepRunResult

        seen = {}

        def probe(components, **kwargs):
            seen["components"] = components
            return []

        monkeypatch.setattr(
            "chipcompiler.cli.inspection.env_probe.probe_environment",
            probe,
        )

        pdk = SimpleNamespace(
            root=tmp_path / "ics55",
            mapping_file=None,
            sdc=None,
            validate=lambda: None,
        )
        monkeypatch.setattr(
            "chipcompiler.data.load_workspace",
            lambda _path: SimpleNamespace(
                name="workspace", pdk=pdk, flow=SimpleNamespace(data={"steps": []})
            ),
        )

        class Flow:
            def __init__(self, workspace):
                self.workspace = workspace
                self.workspace_steps = [
                    SimpleNamespace(
                        name="placement",
                        tool="ecc",
                        input=StepInput(),
                        output=OutputPaths(),
                    )
                ]

            def has_init(self):
                return True

            def create_step_workspaces(self, *, executable_steps=None):
                return None

        monkeypatch.setattr("chipcompiler.engine.EngineFlow", Flow)
        from chipcompiler.engine.reconcile import ReconcileResult

        reconcile_probe = ReconcileResult(
            outcome="resume", persisted=("placement",), target=("placement",)
        )
        monkeypatch.setattr(
            "chipcompiler.engine.reconcile.classify_workspace",
            lambda *args, **kwargs: reconcile_probe,
        )
        monkeypatch.setattr(
            "chipcompiler.engine.reconcile.reconcile_workspace_locked",
            lambda *args, **kwargs: reconcile_probe,
        )
        monkeypatch.setattr(
            "chipcompiler.engine.rerun.selected_step_names",
            lambda flow, **kwargs: ["placement"],
        )
        monkeypatch.setattr(
            "chipcompiler.engine.rerun.bounded_resume_names",
            lambda flow, through: ["placement"],
        )
        monkeypatch.setattr(
            "chipcompiler.engine.rerun.run_resume",
            lambda flow, **kwargs: StepRunResult(ok=True, executed=("placement",)),
        )
        monkeypatch.setattr(
            "chipcompiler.data.create_workspace",
            lambda **_kwargs: pytest.fail("workspace mode must not create a workspace"),
        )

        project_dir = create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "ics55"))
        workspace = Path(project_dir) / "ws"
        (workspace / "home").mkdir(parents=True)
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "db_ecc.json").write_text("{}")
        (workspace / "home" / "flow.json").write_text('{"steps": []}')
        rc = cli_main.run(["run", "--project", project_dir, "--workspace", "ws", "--resume"])

        assert rc == 0
        assert seen["components"] == ("ecc-tools",)


def _capture_preset(seen):
    def fake(preset, *, skip=(), lec_engine=None, insert=()):
        seen["preset"] = preset
        return ("ecc-tools",)

    return fake
