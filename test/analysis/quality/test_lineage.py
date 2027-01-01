"""Bounded resource evidence must not make a suffix PPA-comparable to a full run."""

import hashlib
import json
from pathlib import Path
from shutil import copyfile, copytree

import pytest

from chipcompiler.analysis.quality.assessment import assess
from chipcompiler.analysis.quality.comparison import compatibility
from chipcompiler.analysis.quality.lineage import parent_observation, parent_steps
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.resources import history
from chipcompiler.data.tool.config_reads import PLACEOPT_READS, ConfigRead

from .conftest import write_json
from .parameters import conftest as parameter_fixtures

parameter_workspace = parameter_fixtures.parameter_workspace


def _output(parent: Path, child: Path, step: dict, doc: dict, bindings: dict) -> dict:
    name = step["name"]
    golden = name == "synthesis"
    folder = parent / step["directory"]
    attempt = step["active_generation_id"]
    manifest = {"attempt_id": attempt, "step_id": name, "files": []}
    result = {"step": name, "tool": step["tool"], "state": "Success"}
    (folder / "output").mkdir()
    for role, suffix, alias in (("verilog", "v", "netlist"), ("def", "def", "def")):
        if golden and role == "def":
            continue
        filename = f"design_{name}.{suffix}"
        path = folder / "output" / filename
        data = filename.encode()
        path.write_bytes(data)
        result[role] = {"path": str(path.relative_to(parent)), "exists": True}
        facts = {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
        manifest["files"].append({"relative_path": str(path.relative_to(folder)), **facts})
        if doc["mode"] == "bounded":
            frozen = child / "origin" / (("golden_" if golden else "") + filename)
            copyfile(path, frozen)
            bindings["goldenNetlist" if golden else alias] = str(frozen)
        else:
            frozen = child / path.relative_to(parent)
        doc["entry_inputs"]["golden_verilog" if golden else role] = {
            "path": str(frozen.relative_to(child)),
            **facts,
        }
    step["manifest_sha256"] = write_json(
        folder / ".generations" / attempt / "artifact-manifest.v1.json", manifest
    )
    for payload in ("state.json", ".generations/head.json"):
        file = folder / payload
        write_json(
            file, {**json.loads(file.read_text()), "manifest_sha256": step["manifest_sha256"]}
        )
    return result


@pytest.fixture
def fork(parameter_workspace, tmp_path):
    def make(mode="bounded"):
        parent = parameter_workspace(
            "parent",
            extra_steps={"rcx": "ecc"},
            explicit={
                "sta.liberty": [{"corner": "slow", "temperature": 100, "path": ["slow.lib"]}],
                "sta.signoff": [{"slow": ["worst"]}],
            },
        ).path
        child = tmp_path / "child"
        child.mkdir()
        (child / "home").mkdir()
        start = "cts"
        source = {"workspace_id": "parent", "workspace_path": str(parent)}
        derived = {
            "workspace_id": "child",
            "workspace_path": str(child),
            "source_workspace_id": "parent",
            "branch_from": {"source_workspace_id": "parent", "source_step": start},
        }
        write_json(
            tmp_path / "project.json",
            {
                "schema_version": 1,
                "workspaces": [source, derived],
                "project_id": "local",
            },
        )
        snapshot = json.loads((parent / "home/engineering-snapshot.json").read_text())
        snapshot["workspaceSpec"].update(
            design={"topModule": "tiny", "clockPort": "clk"}, inputMode="rtl"
        )
        snapshot["workspaceSpec"]["pdk"]["version"] = "release"
        flow = snapshot["flow"]
        flow.update(
            ecc_version="local-build",
            tools={"placeopt": "native-a", "ecc": "native-b"},
            topology={"steps": {start: {"design_source": "placement"}}},
        )
        steps = flow["steps"]
        steps.insert(-1, steps.pop())
        prefix = steps[:3]
        doc = {
            "schema_version": 1,
            "source_workspace_id": "parent",
            "source_workspace_path": str(parent),
            "mode": mode,
            "entry_step": start,
            "end_step": "sta",
            "branch_step": start,
            "lineage_chain": [{**source, "mode": mode, "branch_step": start}],
            "inherited_steps": {
                step["name"]: {
                    "directory": step["directory"],
                    "state": "Success",
                    "source_workspace_id": "parent",
                }
                for step in prefix
            },
            "entry_inputs": {},
        }
        for folder in (parent, child):
            (folder / "origin").mkdir()
            (folder / "origin/top.sdc").write_text("create_clock -period 8 clk")
        (parent / "origin/top.v").write_text("module tiny(); endmodule")
        bindings = {}
        outputs = [_output(parent, child, step, doc, bindings) for step in (prefix[0], prefix[-1])]
        snapshot["stepOutputs"] = {"steps": outputs}
        entry = parent / steps[3]["directory"]
        design = {role: str(parent / outputs[-1][role]["path"]) for role in ("def", "verilog")}
        req = json.loads((entry / "req.json").read_text())
        write_json(entry / "req.json", {**req, "inputs": {"design": design}})
        (entry / "params.json").touch()
        write_json(parent / "home/engineering-snapshot.json", snapshot)
        write_json(parent / "home/flow.json", flow)
        if mode == "continuation":
            copyfile(parent / "origin/top.v", child / "origin/top.v")
            for step in prefix:
                copytree(parent / step["directory"], child / step["directory"])
        else:
            snapshot["workspaceSpec"]["inputMode"] = "postSynthesis"
            snapshot["workspaceBindings"] = {"inputs": bindings}
        snapshot["workspaceId"] = "child"
        flow.pop("ecc_version")
        flow.pop("tools")
        flow["steps"] = (prefix if mode == "continuation" else []) + [
            {
                "name": step["name"],
                "tool": step["tool"],
                "directory": step["directory"],
                "state": "Unstart",
            }
            for step in steps[3:]
        ]
        write_json(child / "home/engineering-snapshot.json", snapshot)
        write_json(child / "home/flow.json", flow)
        write_json(child / "home/upstream_provenance.json", doc)
        copyfile(parent / "home/params.toml", child / "home/params.toml")
        project = Project(tmp_path)
        return assess(project.workspace("child"), details=True), assess(project.workspace("parent"))

    return make


@pytest.mark.parametrize("mode", ["bounded", "continuation"])
def test_parent_supplies_observations_only_for_the_pending_suffix(fork, mode):
    child, parent = fork(mode)
    before = compatibility(child.sample, parent.sample)
    assert parent_steps(child, parent) == {"cts", "routing", "rcx", "sta"}
    assert parent_observation(child, parent, "sta")
    assert not parent_observation(child, parent, "placement")
    assert not parent_observation(parent, child, "sta")
    assert compatibility(child.sample, parent.sample) == before
    if mode == "bounded":
        assert before == "incompatible"
    assert child.ws.unchanged() and parent.ws.unchanged()


@pytest.mark.parametrize("key", ["constraints", "pdk", "models"])
def test_environment_change_is_not_forgiven_by_the_fork(fork, key):
    child, parent = fork()
    child.sample["fingerprint"]["axes"][key] = "changed"
    assert not parent_steps(child, parent)


@pytest.mark.parametrize("kind", ["ecc", "build", "tool.placeopt"])
def test_recorded_different_build_is_excluded(fork, kind):
    child, parent = fork()
    child.sample["fingerprint"]["parts"]["tools"] = {kind: "new"}
    assert not parent_steps(child, parent)


def test_an_edit_only_blocks_the_affected_suffix(fork):
    child, parent = fork()
    child.ws.snapshot["workspaceSpec"]["parameters"]["sta.max_paths"] = 23
    assert parent_steps(child, parent) == {"cts", "routing", "rcx"}
    child.ws.snapshot["workspaceSpec"]["parameters"]["timing_opt.hold_margin"] = 0.22
    assert not parent_steps(child, parent)


@pytest.mark.parametrize("param", ["route.bottom_layer", "route.top_layer"])
def test_placeopt_routing_layer_edits_invalidate_cts_and_routing(fork, param):
    child, parent = fork()
    child.ws.snapshot["workspaceSpec"]["parameters"][param] = "MET4"
    inherited = parent_steps(child, parent)
    assert "cts" not in inherited
    assert "routing" not in inherited


@pytest.mark.parametrize("step", ["cts", "routing"])
@pytest.mark.parametrize(
    ("config_key", "path"),
    [
        ("placeopt", ("gpugr_bottom_routing_layer",)),
        ("placeopt", ("gpugr_top_routing_layer",)),
        ("routing", ("RT", "-bottom_routing_layer")),
        ("routing", ("RT", "-top_routing_layer")),
    ],
)
def test_placeopt_cts_and_routing_declare_routing_layer_reads(step, config_key, path):
    assert any(read.overlaps(config_key, path) for read in PLACEOPT_READS[step])


def test_unchanged_unverified_legalization_allows_the_pending_suffix(fork):
    child, parent = fork()
    rows = assess(parent.ws, details=True).parameters["records"]
    padding = next(row for row in rows if row["key"] == "legalization.cell_padding_sites")
    assert padding["drift"] == ["unverified_config"]
    assert parent_steps(child, parent) == {"cts", "routing", "rcx", "sta"}


def test_edited_unverified_legalization_blocks_cts_and_later_steps(fork):
    child, parent = fork()
    planned = child.ws.snapshot["workspaceSpec"]["parameters"]
    planned["legalization.cell_padding_sites"] = 2
    assert not parent_steps(child, parent)


@pytest.mark.parametrize("verified", ["parent", "child"])
def test_equal_padding_with_different_config_reads_blocks_cts(fork, monkeypatch, verified):
    reads = PLACEOPT_READS["cts"]
    padding = ConfigRead("optimization", ("cts_legalization", "cell_padding_sites"))
    if verified == "parent":
        monkeypatch.setitem(PLACEOPT_READS, "cts", (*reads, padding))
    child, parent = fork()
    assert parent_steps(child, parent) == {"cts", "routing", "rcx", "sta"}
    monkeypatch.setitem(PLACEOPT_READS, "cts", reads if verified == "parent" else (*reads, padding))
    assert not parent_steps(child, parent)


@pytest.mark.parametrize(
    "file",
    [
        "origin/design_placement.def",
        "origin/design_placement.v",
        "origin/golden_design_synthesis.v",
        "../parent/custom_placement/output/design_placement.def",
        "../parent/custom_placement/output/design_placement.v",
    ],
)
def test_modified_input_or_published_source_invalidates_handoff(fork, file):
    child, parent = fork()
    (child.ws.path / file).write_text("changed")
    assert not parent_steps(child, parent)


@pytest.mark.parametrize(
    "kind",
    [
        "symlink",
        "path",
        "digest",
        "missing",
        "parent",
        "chain",
        "producer",
        "branch",
        "archived",
        "generation",
    ],
)
def test_missing_or_unrelated_evidence_is_rejected(fork, kind):
    child, parent = fork()
    file = child.ws.path / "home/upstream_provenance.json"
    doc = json.loads(file.read_text())
    if kind == "symlink":
        path = child.ws.path / doc["entry_inputs"]["def"]["path"]
        path.unlink()
        path.symlink_to(parent.ws.path / "custom_placement/output/design_placement.def")
    elif kind == "path":
        doc["entry_inputs"]["verilog"]["path"] = (
            "../parent/custom_placement/output/design_placement.v"
        )
    elif kind == "digest":
        doc["entry_inputs"]["def"]["sha256"] = "a" * 64
    elif kind == "missing":
        doc["entry_inputs"].pop("def")
    elif kind == "parent":
        doc["source_workspace_path"] = str(child.ws.path)
    elif kind == "chain":
        doc["lineage_chain"][-1]["workspace_id"] = "other"
    elif kind == "producer":
        doc["inherited_steps"]["placement"]["source_workspace_id"] = "other"
    elif kind == "branch":
        child.ws.entry["branch_from"]["source_step"] = "routing"
    elif kind == "archived":
        parent.ws.entry["status"] = "archived"
    elif kind == "generation":
        parent.ws = Project(parent.ws.path.parent).workspace("parent")
        parent.ws.snapshot["flow"]["steps"][2]["manifest_sha256"] = "changed"
    write_json(file, doc)
    assert not parent_steps(child, parent)


@pytest.mark.parametrize(
    "change", ["tool", "version", "parameters", "settings_drift", "missing_attempt"]
)
def test_a_later_mismatch_keeps_only_the_verified_prefix(fork, change):
    child, parent = fork()
    if change == "tool":
        child.ws.step("routing")["tool"] = "different"
    elif change == "version":
        child.sample["fingerprint"]["parts"]["tools"] = {"tool.ecc": "new"}
    elif change in ("settings_drift", "parameters"):
        row = next(
            item
            for item in child.parameters["records"]
            if item["firstAffected"] == "routing" and not item["outputOnly"]
        )
        if change == "parameters":
            parent.settings.values.pop(row["key"])
        else:
            row["drift"] = ["modified_config"]
    else:
        parent.settings.by_step.pop("routing")
    # The first ECC consumer after the two PlaceOpt steps is RCX.
    expected = {"cts", "routing"} if change == "version" else {"cts"}
    assert parent_steps(child, parent) == expected


@pytest.mark.parametrize(
    "change", ["design", "manual_library", "corners", "missing_build", "inputs", "scope", "running"]
)
def test_unverified_configuration_is_not_a_source(fork, change):
    child, parent = fork("continuation" if change == "inputs" else "bounded")
    if change == "design":
        child.ws.snapshot["workspaceSpec"]["design"]["topModule"] = "different"
    elif change == "manual_library":
        for item in (child, parent):
            item.ws.snapshot["workspaceSpec"]["pdk"]["mode"] = "manual"
            item.ws.snapshot.setdefault("workspaceBindings", {})["pdk"] = {
                "files": {"liberty": item.ws.workspace_id}
            }
    elif change == "corners":
        child.sample["fingerprint"]["parts"]["corners"].pop("configured")
    elif change == "missing_build":
        parent.sample["fingerprint"]["parts"].pop("tools")
    elif change == "inputs":
        child.sample["fingerprint"]["axes"]["inputs"] = "changed"
    elif change == "scope":
        child.ws.steps.pop()
    else:
        child.ws.step("cts")["state"] = "Ongoing"
    assert not parent_steps(child, parent)


def test_fork_handoff_only_enables_observational_step_costs(fork):
    child, parent = fork()
    project = Project(child.ws.path.parent)
    selection = project.select("child", None, 1)
    for step in parent.ws.steps:
        step["runtime"] = "0:00:09"
    child.parameters["preview"]["affected"] = ["cts", "routing", "rcx", "sta"]
    child.ws.snapshot["workspaceSpec"]["parameters"]["sta.max_paths"] = 23
    report, cost = history(project, selection, child, [parent])
    assert report["workspaces"][1]["match"] == "incompatible"
    assert {r["step"] for r in report["steps"] if r["reference"] == "observational"} == {
        "cts",
        "routing",
        "rcx",
    }
    for row in report["steps"][:3]:
        assert row["sourceIds"] == ["parent"]
        assert row["currentSeconds"] is None and row["elapsedSeconds"]["median"] == 9
        assert "parent_input_verified" in row["conditions"]
    assert report["steps"][-1]["sourceIds"] == []
    assert not any(row["matched"] for row in cost["estimates"])
    assert (cost["elapsedSeconds"], cost["peakRssMiB"]) == (27, None)
    assert cost["coveredSteps"] == []
    assert compatibility(child.sample, parent.sample) == "incompatible"
