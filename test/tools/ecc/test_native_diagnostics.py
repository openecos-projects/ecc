import ctypes
import json
import sys
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccStep, OriginDesign, Workspace
from chipcompiler.data.handshake import DesignFiles
from chipcompiler.data.types import AnalysisData
from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.tools import ecc
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.utility.log import capture_stdio_to_file
from test.flow_fixture import bind_design_producer
from test.tools.ecc.sta_requests import sta_step_with_request


@pytest.fixture(autouse=True)
def native_available(monkeypatch):
    monkeypatch.setattr(runner, "is_eda_exist", lambda: True)


def test_failed_sta_reports_missing_spef_and_rcx_repair(tmp_path, monkeypatch):
    config = tmp_path / "config/sta_ecc.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "TYP", "temperature": 25, "path": ["typ.lib"]}],
                "signoff": [{"TYP": ["TYPICAL"]}],
            }
        )
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        config={"sta": config},
    )
    step = sta_step_with_request(tmp_path, {AnalysisData.PARASITICS: "rcx_ecc"})
    step.subflow.path = tmp_path / "sta_ecc/subflow.json"
    sdc = tmp_path / "gcd.sdc"
    sdc.touch()
    workspace.pdk.sdc = sdc
    monkeypatch.setattr(runner, "get_eda_instance", lambda **kwargs: Mock())

    with pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(workspace, step)

    error = caught.value.error
    assert (error.code, error.substage) == ("sta.spef_missing", "read_spef")
    assert error.facts == {
        "producer": "rcx",
        "corner": "TYPICAL",
        "path": str(tmp_path / "rcx_ecc/output/gcd_TYPICAL_25C.spef"),
    }
    assert error.actions and error.actions[0].get("cli_command") == "ecc run --only rcx"


@pytest.mark.parametrize("failure", [None, ValueError("invalid RCX configuration")])
def test_failed_rcx_reports_missing_corner_technology(tmp_path, monkeypatch, failure):
    mapping = tmp_path / "tech.map"
    mapping.touch()
    config = tmp_path / "rcx.json"
    missing = tmp_path / "slow.itf"
    config.write_text(
        json.dumps(
            {
                "mapping_file": mapping.name,
                "corners": [{"name": "slow", "process_file": missing.name}],
            }
        )
    )
    workspace = Workspace(directory=tmp_path, config={"rcx": config})
    step = ecc.build_step(workspace, "rcx", None, None)
    ecc.build_step_space(step)
    native = Mock()
    native.init_rcx.return_value = False
    native.init_rcx.side_effect = failure
    monkeypatch.setattr(runner, "get_eda_instance", lambda **kwargs: native)

    with pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(workspace, step)

    native.init_rcx.assert_called_once()
    assert caught.value.__cause__ is failure
    error = caught.value.error
    assert (error.code, error.substage) == ("rcx.spef_or_tech_missing", "read_tech")
    assert error.facts == {"path": str(missing), "field": "process_file", "corner": "slow"}
    assert error.actions and error.actions[0].get("rerun_from_step") == "rcx"


def test_failed_rcx_reports_missing_config(tmp_path, monkeypatch):
    config = tmp_path / "rcx.json"
    workspace = Workspace(directory=tmp_path, config={"rcx": config})
    monkeypatch.setattr(runner, "run_rcx", lambda **kwargs: False)
    with pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(workspace, EccStep(name="rcx"))
    error = caught.value.error
    assert (error.code, error.substage) == ("rcx.spef_or_tech_missing", "read_tech")
    assert error.facts == {"path": str(config), "field": "rcx"}


def test_failed_post_floorplan_reports_missing_macro_location(tmp_path, monkeypatch):
    macro = tmp_path / "macro_location.tcl"
    workspace = Workspace(directory=tmp_path, config={"macro_location": macro})
    monkeypatch.setattr(runner, "run_post_floorplan", lambda **kwargs: False)

    with pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(workspace, EccStep(name="post_floorplan"))

    error = caught.value.error
    assert (error.code, error.substage) == (
        "post_floorplan.macro_location_mismatch",
        "macro_location",
    )
    assert error.facts == {"path": str(macro)}
    assert error.actions and error.actions[0].get("rerun_from_step") == "macro_placement"


@pytest.mark.parametrize("source", ["exception", "stdio", "legacy"])
@pytest.mark.parametrize(
    ("name", "method", "line", "code", "stage"),
    [
        (
            "post_floorplan",
            "run_fp",
            "ERROR: PDN power layer MET6 not found",
            "post_floorplan.pdn_error",
            "pdn",
        ),
        (
            "rcx",
            "run_rcx",
            "ERROR: RCX extraction produced no SPEF artifacts to publish",
            "rcx.spef_or_tech_missing",
            "spef_publication",
        ),
    ],
)
def test_native_diagnostic_uses_exception_or_buffered_output(
    tmp_path, monkeypatch, source, name, method, line, code, stage
):
    monkeypatch.delenv("ECC_THREADS", raising=False)
    mapping = tmp_path / "tech.map"
    mapping.touch()
    config = tmp_path / "rcx.json"
    config.write_text(json.dumps({"mapping_file": str(mapping)}))
    floorplan = tmp_path / "floorplan.json"
    floorplan.write_text("{}")
    workspace = Workspace(directory=tmp_path, config={"rcx": config, "floorplan": floorplan})
    step = ecc.build_step(workspace, name, None, None)
    ecc.build_step_space(step)
    native = Mock()
    failure = RuntimeError(line if source == "exception" else "native call failed")

    def fail(*args):
        if source == "legacy":
            sys.stdout.write(line)
            return False
        if source == "stdio":
            ctypes.CDLL(None).printf(b"%s", line.encode())
        raise failure

    getattr(native, method).side_effect = fail
    module = native if source == "legacy" else EccDbModule(native)
    with capture_stdio_to_file(step.log.file), pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(workspace, step, module)
    assert caught.value.__cause__ is (None if source == "legacy" else failure)
    error = caught.value.error
    assert (error.code, error.substage) == (code, stage)
    assert error.actions and error.actions[0].get("rerun_from_step") == name


def test_buffered_errors_before_attempt_do_not_mask_unmatched_failure(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path)
    step = EccStep(name="post_floorplan")
    step.log.file = tmp_path / "step.log"
    run = Mock(return_value=False)
    monkeypatch.setattr(runner, "run_post_floorplan", run)
    with capture_stdio_to_file(step.log.file):
        sys.stderr.write("ERROR: PDN power layer MET6 not found")
        assert ecc.run_step(workspace, step) is False

        failure = KeyError("unknown setting")
        run.side_effect = failure
        ctypes.CDLL(None).printf(b"\nERROR: PDN power layer MET7 not found")
        with pytest.raises(KeyError) as caught:
            ecc.run_step(workspace, step)
        assert caught.value is failure


def test_missing_upstream_bundle_respects_compressed_def_fallback(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path)
    bundle = tmp_path / "12_routing_ecc/output/design.edb"
    layout = bundle.with_name("gcd.def")
    step = ecc.build_step(workspace, "filler", layout, None, bundle)
    bind_design_producer(step, DesignFiles(db=bundle, def_=layout))
    monkeypatch.setattr(runner, "run_filler", lambda **kwargs: False)

    with pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(workspace, step)
    error = caught.value.error
    assert (error.code, error.substage) == ("step.upstream_artifact_missing", "load_data")
    assert error.facts == {"input": "db", "producer": "routing", "path": str(bundle)}
    assert error.actions and error.actions[0].get("rerun_from_step") == "routing"

    layout.parent.mkdir(parents=True, exist_ok=True)
    layout.with_suffix(".def.gz").touch()
    assert ecc.run_step(workspace, step) is False


def test_failed_power_checks_non_nominal_spef(tmp_path, monkeypatch):
    nominal = tmp_path / "typ.spef"
    nominal.touch()
    items = [
        {"corner": "TYP", "rcx_corner": "TYPICAL", "spef_file": str(nominal)},
        {"corner": "MAX", "rcx_corner": "Cworst", "spef_file": str(tmp_path / "slow.spef")},
    ]
    monkeypatch.setattr(runner, "run_power_analysis", lambda **kwargs: False)
    monkeypatch.setattr(runner, "has_parasitics", lambda *_: True)
    monkeypatch.setattr(runner, "collect_sta_signoff_items", lambda *_: items)
    with pytest.raises(StepDiagnosticError) as caught:
        ecc.run_step(Workspace(directory=tmp_path), EccStep(name="power_analysis"))
    error = caught.value.error
    assert (error.code, error.substage) == ("step.upstream_artifact_missing", "read_spef")
    assert error.facts == {
        "producer": "rcx",
        "corner": "Cworst",
        "path": str(tmp_path / "slow.spef"),
    }
