import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.data.candidate_artifacts import sha256_path
from agent.data.candidate_materialization import (
    CandidateMaterializationError,
    materialize_candidate_config,
)
from agent.data.parameter_application_receipt import build_parameter_application_receipt
from agent.runtime_support import AgentApplicationError as RuntimeApiError
from agent.workspace_api import (
    _candidate_parameter_receipt,
    _parameter_receipt_context,
    _stable_hash,
)
from chipcompiler.data import OriginDesign
from chipcompiler.data.parameter import load_parameter
from test.flow_fixture import step_fields

HASH = "sha256:" + "a" * 64
PRODUCER = Path(__file__).parents[1] / "data/parameter_runtime_observer.py"
TOOL = {
    "name": "DREAMPlace",
    "revision": "ecc.agent.dreamplace_parameter_observer.v3",
    "source_sha256": sha256_path(PRODUCER),
}


def _write_unknown_runtime_report(analysis: Path, *, knob_id: str, written_value: object) -> None:
    (analysis / "parameter_runtime_report.v2.json").write_text(
        json.dumps(
            {
                "knob_id": knob_id,
                "written_value": written_value,
                "tool": TOOL,
                "schema_version": "tool.parameter_runtime_report.v2",
                "status": "unknown",
                "actual_value": None,
                "reason": "Required runtime observation is unavailable.",
                "observation": {},
            }
        ),
        encoding="utf-8",
    )


def _materialized_workspace(
    tmp_path: Path,
    *,
    candidate_id: str,
    knob_id: str,
    before: object,
    written: object,
) -> tuple[SimpleNamespace, Path]:
    tech = tmp_path / "pdk" / "prtech" / "techLEF" / "N551P6M_ecos.lef"
    tech.parent.mkdir(parents=True)
    tech.write_text(
        "UNITS\n  DATABASE MICRONS 1000 ;\nEND UNITS\nSITE core7\n  SIZE 0.2 BY 1.4 ;\nEND core7\n",
        encoding="utf-8",
    )
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (origin / "constraints.sdc").write_text("create_clock clk\n", encoding="utf-8")
    (origin / "filelist").write_text("top.v\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    from chipcompiler.data.workspace.config import save_workspace_config

    assert save_workspace_config(tmp_path, {"pdk_root": str(tmp_path / "pdk")})
    config = tmp_path / "config" / "dreamplace.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({knob_id.removeprefix("place."): before}), encoding="utf-8")
    workspace = SimpleNamespace(
        directory=tmp_path,
        design=OriginDesign(),
        config={"dreamplace": config},
        parameters=load_parameter(home / "params.toml"),
        pdk=SimpleNamespace(tech=tech, site_core="core7"),
        flow=SimpleNamespace(
            data={
                "schema_version": 3,
                "steps": [
                    {
                        "name": "placement",
                        "tool": "dreamplace",
                        **step_fields("placement", "dreamplace"),
                    }
                ],
            }
        ),
    )
    materialize_candidate_config(
        workspace,
        "placement",
        [{"knob_id": knob_id, "value": written}],
        candidate_id,
    )
    return workspace, tmp_path / "analysis" / "candidate_materialization.v1.json"


def test_candidate_parameter_receipt_is_written_atomically(tmp_path: Path) -> None:
    workspace, materialization = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-1",
        knob_id="place.target_density",
        before=0.5,
        written=0.85,
    )
    analysis = tmp_path / "analysis"
    _write_unknown_runtime_report(
        analysis,
        knob_id="place.target_density",
        written_value=0.85,
    )
    request = SimpleNamespace(
        candidate_id="candidate-1",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )

    receipt = _candidate_parameter_receipt(
        workspace,
        request,
        ".agent/candidates/candidate-1",
        materialization,
        parent_flow_sha256=HASH,
    )

    receipt_path = analysis / "parameter_application_receipt.v2.json"
    assert receipt_path.is_file()
    assert json.loads(receipt_path.read_text(encoding="utf-8")) == receipt
    assert sha256_path(receipt_path) is not None
    assert receipt["tool"] == TOOL
    assert receipt["context"]["parameter_card_sha256"] == HASH
    materialization_ref = receipt["materialization"]
    assert materialization_ref["target_step"] == "placement"
    assert materialization_ref["config_ref"] == "home/params.toml"
    assert materialization_ref["before_snapshot_ref"].endswith("parameters.before.json")
    assert materialization_ref["after_snapshot_ref"].endswith("parameters.after.json")
    assert materialization_ref["receipt_sha256"] != materialization_ref["registry_sha256"]


@pytest.mark.parametrize("filelist_name", ["design.f", "filelist", None])
def test_parameter_receipt_context_aggregates_all_rtl_and_sdc_files(
    tmp_path: Path, filelist_name: str | None
) -> None:
    workspace, _ = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-multifile",
        knob_id="place.target_density",
        before=0.5,
        written=0.85,
    )
    origin = tmp_path / "origin"
    (origin / "worker.v").write_text("module worker; endmodule\n", encoding="utf-8")
    (origin / "timing.sdc").write_text("set_input_delay 1 clk\n", encoding="utf-8")
    rtl_paths = sorted(origin.glob("*.v"))
    if filelist_name is None:
        (origin / "filelist").unlink()
        filelist_sha256 = _stable_hash({"rtl_files": [f"origin/{path.name}" for path in rtl_paths]})
    else:
        filelist = origin / filelist_name
        filelist.write_text("+define+FAST\ntop.v\nworker.v\n", encoding="utf-8")
        if filelist_name == "design.f":
            workspace.parameters.data["file_list"] = "origin/design.f"
            workspace.design.input_filelist = filelist
        filelist_sha256 = sha256_path(filelist)
    request = SimpleNamespace(
        candidate_id="candidate-multifile",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        seed=17,
    )

    context = _parameter_receipt_context(workspace, request, HASH)

    rtl_sha256 = _stable_hash({"files": [sha256_path(path) for path in rtl_paths]})
    sdc_sha256 = _stable_hash(
        {"files": [sha256_path(path) for path in sorted(origin.glob("*.sdc"))]}
    )
    assert context["filelist_sha256"] == filelist_sha256
    assert context["rtl_sha256"] == rtl_sha256
    assert context["sdc_sha256"] == sdc_sha256
    assert context["design_sha256"] == _stable_hash(
        {
            "rtl_sha256": rtl_sha256,
            "filelist_sha256": filelist_sha256,
            "sdc_sha256": sdc_sha256,
        }
    )


def test_parameter_receipt_context_uses_loaded_pdk_tech(
    tmp_path: Path,
) -> None:
    workspace, _ = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-canonical-config",
        knob_id="place.target_density",
        before=0.5,
        written=0.85,
    )
    request = SimpleNamespace(
        candidate_id="candidate-canonical-config",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        seed=17,
    )

    context = _parameter_receipt_context(workspace, request, HASH)

    assert context["pdk_sha256"] == sha256_path(workspace.pdk.tech)
    assert context["site_width_dbu"] == 200


def test_cell_padding_receipt_preserves_surface_site_value(tmp_path: Path, monkeypatch) -> None:
    workspace, materialization = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-padding",
        knob_id="place.cell_padding_sites",
        before=0,
        written=1,
    )
    request = SimpleNamespace(
        candidate_id="candidate-padding",
        target_step="placement",
        patch=[{"knob_id": "place.cell_padding_sites", "value": 1}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )
    monkeypatch.setattr(
        "agent.workspace_api._parameter_receipt_context",
        lambda *_args: {"site_width_dbu": 200},
    )
    _write_unknown_runtime_report(
        tmp_path / "analysis",
        knob_id="place.cell_padding_sites",
        written_value=1,
    )
    receipt = _candidate_parameter_receipt(
        workspace,
        request,
        ".agent/candidates/candidate-padding",
        materialization,
        parent_flow_sha256="sha256:" + "0" * 64,
    )
    assert receipt["requested"] == {
        "knob_id": "place.cell_padding_sites",
        "value": 1,
        "unit": "site",
    }
    assert receipt["materialization"]["written_value"] == 1
    assert receipt["materialization"]["unit"] == "site"


def test_candidate_parameter_receipt_rejects_incomplete_materialization(tmp_path: Path) -> None:
    analysis = tmp_path / "analysis"
    analysis.mkdir()
    materialization = analysis / "candidate_materialization.v1.json"
    materialization.write_text(
        json.dumps({"patch": [{"knob_id": "place.target_density", "value": 0.85}]}),
        encoding="utf-8",
    )
    request = SimpleNamespace(
        candidate_id="candidate-1",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )

    with pytest.raises(CandidateMaterializationError):
        _candidate_parameter_receipt(
            SimpleNamespace(directory=tmp_path),
            request,
            ".agent/candidates/candidate-1",
            materialization,
            parent_flow_sha256=HASH,
        )


def test_candidate_receipt_preserves_minimal_runtime_observation(
    tmp_path: Path,
) -> None:
    workspace, materialization = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-floor",
        knob_id="place.target_density",
        before=0.5,
        written=0.2,
    )
    analysis = tmp_path / "analysis"
    observation = {
        "target_density": 0.8,
        "density_tensor_value": 0.8,
        "density_operator_call_count": 4,
        "utilization_floor": 0.8,
    }
    (analysis / "parameter_runtime_report.v2.json").write_text(
        json.dumps(
            {
                "schema_version": "tool.parameter_runtime_report.v2",
                "knob_id": "place.target_density",
                "written_value": 0.2,
                "tool": TOOL,
                "status": "effective",
                "actual_value": 0.8,
                "reason": None,
                "observation": observation,
            }
        ),
        encoding="utf-8",
    )
    request = SimpleNamespace(
        candidate_id="candidate-floor",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.2}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )

    receipt = _candidate_parameter_receipt(
        workspace,
        request,
        ".agent/candidates/candidate-floor",
        materialization,
        parent_flow_sha256=HASH,
    )

    assert receipt["observation"] == observation
    assert receipt["actual_value"] == 0.8
    assert receipt["status"] == "effective"
    assert receipt["schema_version"] == "tool.parameter_application_receipt.v2"


def test_candidate_parameter_receipt_rejects_runtime_report_for_another_knob(
    tmp_path: Path,
) -> None:
    workspace, materialization = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-density",
        knob_id="place.target_density",
        before=0.5,
        written=0.85,
    )
    _write_unknown_runtime_report(
        tmp_path / "analysis", knob_id="place.density_weight", written_value=0.001
    )
    request = SimpleNamespace(
        candidate_id="candidate-density",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )

    with pytest.raises(RuntimeApiError, match="runtime report"):
        _candidate_parameter_receipt(
            workspace,
            request,
            ".agent/candidates/candidate-density",
            materialization,
            parent_flow_sha256=HASH,
        )


def test_candidate_parameter_receipt_requires_parent_flow_sha256(
    tmp_path: Path,
) -> None:
    workspace, materialization = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-no-parent",
        knob_id="place.target_density",
        before=0.5,
        written=0.85,
    )
    _write_unknown_runtime_report(
        tmp_path / "analysis",
        knob_id="place.target_density",
        written_value=0.85,
    )
    request = SimpleNamespace(
        candidate_id="candidate-no-parent",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )

    with pytest.raises(RuntimeApiError, match="parent flow"):
        _candidate_parameter_receipt(
            workspace,
            request,
            ".agent/candidates/candidate-no-parent",
            materialization,
        )


def test_candidate_parameter_receipt_rejects_stripped_unknown_ecc_revision(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace, materialization = _materialized_workspace(
        tmp_path,
        candidate_id="candidate-unknown-revision",
        knob_id="place.target_density",
        before=0.5,
        written=0.85,
    )
    _write_unknown_runtime_report(
        tmp_path / "analysis",
        knob_id="place.target_density",
        written_value=0.85,
    )
    request = SimpleNamespace(
        candidate_id="candidate-unknown-revision",
        target_step="placement",
        patch=[{"knob_id": "place.target_density", "value": 0.85}],
        context_sha256=HASH,
        parameter_card_sha256=HASH,
        seed=17,
    )
    monkeypatch.setattr("agent.workspace_api.chipcompiler.__version__", " unknown ")

    with pytest.raises(RuntimeApiError, match="ECC revision"):
        _candidate_parameter_receipt(
            workspace,
            request,
            ".agent/candidates/candidate-unknown-revision",
            materialization,
            parent_flow_sha256=HASH,
        )


def test_parameter_receipt_rejects_unbound_tool_metadata() -> None:
    with pytest.raises(ValueError, match="tool metadata"):
        build_parameter_application_receipt(
            receipt_id="parameter-receipt-1",
            tool={"name": "DREAMPlace", "revision": "bound"},
            context={"stage": "placement"},
            requested={"knob_id": "place.target_density", "value": 0.85, "unit": "ratio"},
            materialization={},
            runtime_report={
                "schema_version": "tool.parameter_runtime_report.v2",
                "status": "unknown",
                "actual_value": None,
                "reason": "Not observed.",
                "observation": {},
            },
        )
