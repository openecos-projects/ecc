"""PlaceOpt routing input consistency and supplemental Liberty coverage."""

import json
from pathlib import Path

import pytest

from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools import ecc
from chipcompiler.tools.ecc_placeopt.config import write_step_config
from chipcompiler.tools.ecc_placeopt.liberty import select_setup_libs
from chipcompiler.tools.ecc_placeopt.modes import build_invocation_plan
from chipcompiler.tools.ecc_placeopt.scenarios import ScenarioInputs
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities


def _plan(workspace, step, placement):
    return build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config=placement,
        optimization_config={},
        scenarios=ScenarioInputs(),
        capabilities=PlaceOptCapabilities(),
    )


@pytest.mark.parametrize("workspace", ["v2"], indirect=True)
def test_placement_routing_file_matches_resolved_bounds(workspace, step):
    baseline = tool_config(Path(ecc.__file__).parent / "configs", "routing_ecc.json", workspace.pdk)
    workspace.config["routing"].write_text(json.dumps(baseline))
    workspace.parameters.data = {
        "step_params": {
            "placement": {
                "place.gpugr_bottom_routing_layer": "MET3",
                "place.gpugr_top_routing_layer": "",
            }
        },
    }
    placement = write_step_config(workspace, step)
    routing = step.directory / "config" / "routing.json"
    rt = json.loads(routing.read_text())["RT"]
    assert rt["-bottom_routing_layer"] == "MET3"
    assert "-top_routing_layer" not in rt
    argv = _plan(workspace, step, placement).argv
    assert argv[argv.index("--rt-config") + 1] == str(routing)
    assert argv[argv.index("--min-route-layer") + 1] == "MET3"
    assert "--max-route-layer" not in argv
    assert json.loads(workspace.config["routing"].read_text()) == baseline


def test_routing_uses_merged_step_thread_budget(workspace, make_step, monkeypatch):
    monkeypatch.delenv("ECC_THREADS")
    monkeypatch.setattr("chipcompiler.utility.threads._available_cpus", lambda: 12)
    step = make_step("routing")
    workspace.config["routing"].write_text(json.dumps({"RT": {"-thread_number": "9"}}))
    workspace.parameters.data = {"config_overrides": {"routing": {"RT": {"-thread_number": 4}}}}
    placement = write_step_config(workspace, step)
    routing = step.directory / "config" / "routing.json"
    assert json.loads(routing.read_text())["RT"]["-thread_number"] == "4"
    argv = _plan(workspace, step, placement).argv
    assert argv[argv.index("--rt-config") + 1] == str(routing)
    assert argv[argv.index("--rt-threads") + 1] == "4"


@pytest.mark.parametrize("name", ["placement", "routing"])
@pytest.mark.parametrize("raw", [2_147_483_647, "2147483647", None])
def test_routing_threads_accept_int32_max_and_omit_null(workspace, make_step, name, raw):
    step = make_step(name)
    workspace.config["routing"].write_text(json.dumps({"RT": {"-thread_number": raw}}))
    _plan(workspace, step, workspace.config["placeopt"])
    placement = write_step_config(workspace, step)
    routing = placement.with_name("routing.json")
    rt = json.loads(routing.read_text())["RT"]
    assert rt == ({} if raw is None else {"-thread_number": "2147483647"})
    argv = _plan(workspace, step, placement).argv
    assert argv[argv.index("--rt-config") + 1] == str(routing)


@pytest.mark.parametrize("name", ["placement", "routing"])
@pytest.mark.parametrize(
    "raw", ["bad", "", "   ", 0, -1, True, 1.5, "3.5", 2_147_483_648, "2147483648"]
)
def test_invalid_routing_threads_fail_before_publication_or_invocation(
    workspace, make_step, name, raw
):
    step = make_step(name)
    invalid = json.dumps({"RT": {"-thread_number": raw}})
    workspace.config["routing"].write_text(invalid)
    message = r"Invalid routing RT\.-thread_number: .*expected a positive integer"
    with pytest.raises(ValueError, match=message):
        write_step_config(workspace, step)
    assert not (step.directory / "config").exists()
    with pytest.raises(ValueError, match=message):
        _plan(workspace, step, workspace.config["placeopt"])

    workspace.config["routing"].write_text("{}")
    placement = write_step_config(workspace, step)
    placement.with_name("routing.json").write_text(invalid)
    with pytest.raises(ValueError, match=message):
        _plan(workspace, step, placement)


def test_supplemental_liberty_cannot_silently_drop_uncovered_cells(workspace):
    selected = workspace.directory / "selected.lib"
    supplemental = workspace.directory / "supplemental.lib"
    selected.write_text("library(sta) { cell(SRAM_A) {} }")
    supplemental.write_text("library(extra) { cell(SRAM_A) {} }")
    groups = [{"corner": "MAX", "path": [str(selected)]}]
    workspace.pdk.libs = [supplemental]
    assert select_setup_libs(workspace, groups, {}) == ([selected], "MAX")

    supplemental.write_text("library(extra) { cell(SRAM_A) {} cell(PLL_B) {} }")
    with pytest.raises(ValueError, match=r"supplemental.lib.*partially overlaps.*SRAM_A.*PLL_B"):
        select_setup_libs(workspace, groups, {})


@pytest.fixture
def manifest_harden_alias(workspace):
    models = workspace.directory / "timing_models"
    models.mkdir()
    selected = models / "mem_ss.lib"
    (models / "manifest.json").write_text(json.dumps({"models": [{"path": selected.name}]}))
    alias = workspace.directory / "mem_harden.lib"
    workspace.pdk.libs = [alias]
    groups = [{"corner": "MAX", "path": [str(selected)]}]
    return selected, alias, groups


def test_manifest_harden_alias_requires_cell_coverage(workspace, manifest_harden_alias):
    selected, alias, groups = manifest_harden_alias
    selected.write_text("library(ss) { cell(SRAM) {} }")

    alias.write_text("library(alias) { cell(SRAM) {} }")
    assert select_setup_libs(workspace, groups, {}) == ([selected], "MAX")

    alias.write_text("library(alias) { cell(SRAM) {} cell(PLL) {} }")
    with pytest.raises(ValueError, match=r"mem_harden\.lib.*partially overlaps.*SRAM.*PLL"):
        select_setup_libs(workspace, groups, {})


@pytest.mark.parametrize("model", ["library(ss) { cell(SRAM) {} }", "library(ss) {}"])
def test_manifest_harden_alias_rejects_uncovered_cells(workspace, manifest_harden_alias, model):
    selected, alias, groups = manifest_harden_alias
    selected.write_text(model)
    alias.write_text("library(alias) { cell(PLL) {} }")
    with pytest.raises(ValueError, match=r"mem_harden\.lib.*uncovered cells.*PLL"):
        select_setup_libs(workspace, groups, {})
