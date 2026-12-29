"""Comparison identity follows historical evidence, never a live installation."""

import json

import pytest

from chipcompiler.analysis.quality.comparison import compatibility, fingerprint
from chipcompiler.analysis.quality.comparison.provenance import match_context


def _read(ws):
    return {"fingerprint": fingerprint(ws)}


def test_moved_archives_and_corner_order_preserve_identity(archive):
    first, second = archive("old"), archive("copy")
    loaded = second.path / "sta/feature/sta.step.json"
    doc = json.loads(loaded.read_text())
    doc["sta"]["loaded_corners"].reverse()
    loaded.write_text(json.dumps(doc))
    second.snapshot["metrics"][0]["corner"] = "cold_m10/rc1"
    before = sorted(second.path.rglob("*"))
    left, right = _read(first), _read(second)
    assert match_context(left, right) == ("verified", [])
    assert left["fingerprint"]["proof"] != right["fingerprint"]["proof"]
    assert right["fingerprint"]["corners"] == {"sta_setup_wns": "cold_m10/rc1"}
    assert "/mounted" not in json.dumps(right)
    assert first.unchanged() and second.unchanged()
    assert sorted(second.path.rglob("*")) == before


@pytest.mark.parametrize(
    ("relative", "axis"),
    [
        ("origin/rtl/design.v", "inputs"),
        ("origin/filelist.f", "inputs"),
        ("origin/pre_CTS/budget.tcl", "constraints"),
        ("origin/post_CTS/budget.tcl", "constraints"),
    ],
)
def test_content_change_under_same_filename(archive, relative, axis):
    first, second = archive("first"), archive("second")
    (second.path / relative).write_text("new input")
    assert match_context(_read(first), _read(second)) == ("incompatible", [f"{axis}_changed"])


@pytest.mark.parametrize(
    ("axis", "change"),
    [
        ("design", lambda ws: ws.snapshot["workspaceSpec"]["design"].update(topModule="other")),
        ("pdk", lambda ws: ws.snapshot["workspaceSpec"]["pdk"].update(commit="e" * 40)),
        ("tools", lambda ws: ws.flow.update(build_commit="d" * 40)),
        ("tools", lambda ws: ws.flow["tools"].update(route_engine="9" * 64)),
        (
            "models",
            lambda ws: ws.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][1].update(
                sha256=["1" * 64]
            ),
        ),
        (
            "corners",
            lambda ws: ws.snapshot["workspaceSpec"]["parameters"]["sta.signoff"][0].update(
                cold=["rc4"]
            ),
        ),
        (
            "seed",
            lambda ws: ws.snapshot["workspaceSpec"]["parameters"].update(
                {"place.random_seed": 200}
            ),
        ),
        ("metrics", lambda ws: ws.qor.update(schema_version=4)),
        ("constraints", lambda ws: ws.snapshot["parameters"].update(frequency_max=120)),
        ("flow", lambda ws: ws.flow.update(topology={"need": "new_data"})),
    ],
)
def test_context_axes_do_not_silently_mix_experiments(archive, axis, change):
    old, new = archive("old"), archive("new")
    change(new)
    reasons = [f"{axis}_changed"]
    if axis == "corners":
        reasons.append("corners_incomplete")
    assert match_context(_read(new), _read(old)) == ("incompatible", reasons)


def test_observed_release_is_not_a_build_and_absent_proof_never_matches(archive, monkeypatch):
    one, two = archive("left"), archive("right")
    for item in (one, two):
        item.flow.pop("build_commit")
        item.flow.pop("tools")
        item.snapshot["workspaceSpec"]["pdk"].pop("commit")
        item.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][0].pop("sha256")
    expected = ("observational", ["models_incomplete", "pdk_incomplete", "tools_incomplete"])
    assert match_context(_read(one), _read(two)) == expected
    monkeypatch.setenv("ECC_BUILD_COMMIT", "a" * 40)
    assert match_context(_read(one), _read(two)) == expected
    two.started["ecc_version"] = "newer"
    assert compatibility(_read(one), _read(two)) == "incompatible"
    assert compatibility({}, {}) == "insufficient"


def test_different_activity_conditions_or_missing_corner_coverage(archive):
    old, new = archive("A"), archive("B")
    power = new.path / "power_analysis/feature/power_analysis.step.json"
    data = json.loads(power.read_text())
    data["vcd_sha256"] = "a" * 64
    power.write_text(json.dumps(data))
    assert match_context(_read(old), _read(new)) == ("incompatible", ["activity_changed"])

    fresh = archive("C")
    path = fresh.path / "sta/feature/sta.step.json"
    data = json.loads(path.read_text())
    data["sta"]["signoff_metrics"]["coverage"]["status"] = "partial"
    path.write_text(json.dumps(data))
    assert match_context(_read(old), _read(fresh)) == ("observational", ["corners_incomplete"])


def test_missing_foreign_oversize_and_changing_inputs_are_unusable(archive, tmp_path):
    from chipcompiler.analysis.quality.comparison.provenance import _ORIGIN_LIMIT

    safe, unsafe = archive("safe"), archive("unsafe")
    (unsafe.path / "origin/escape").symlink_to(tmp_path)
    expected = _read(safe)
    assert compatibility(expected, _read(unsafe)) == "insufficient"
    huge = archive("huge")
    with (huge.path / "origin/large.v").open("wb") as stream:
        stream.truncate(_ORIGIN_LIMIT + 1)
    assert compatibility(expected, _read(huge)) == "insufficient"
    missing = archive("missing")
    (missing.path / "origin/rtl/design.v").unlink()
    assert compatibility(expected, _read(missing)) == "insufficient"
    (safe.path / "origin/rtl/design.v").write_text("changed during review")
    assert not safe.unchanged()


def test_stale_snapshot_is_not_used(archive):
    fresh, stale = archive("fresh"), archive("stale")
    stale.snapshot["flow"]["run_id"] = "older"
    stale_id = _read(stale)
    assert "design" in stale_id["fingerprint"]["missing"]
    assert not stale_id["fingerprint"]["corners"]
    assert compatibility(_read(fresh), stale_id) != "verified"


def test_unrun_measurements_do_not_count_as_a_new_corner_or_tool(archive):
    current, partial = archive("current"), archive("failed")
    for step in partial.flow["steps"]:
        step.update(state="Unstart")
    for step in partial.snapshot["flow"]["steps"]:
        step.update(state="Unstart")
    grade, reasons = match_context(_read(current), _read(partial))
    assert grade == "observational"
    assert "metrics_incomplete" in reasons and "corners_incomplete" in reasons
    assert not any(reason.endswith("_changed") for reason in reasons)


def test_raw_activity_path_cannot_establish_activity_qualification(archive):
    trial = archive("active")
    path = trial.path / "power_analysis/feature/power_analysis.step.json"
    raw = json.loads(path.read_text())
    raw.pop("vcd_sha256")
    raw["vcd_used"] = "/private/pattern.vcd"
    path.write_text(json.dumps(raw))
    context = fingerprint(trial)
    assert context["unqualified"]["power_analysis_computed_total_uw"] == "activity_unverified"
    assert "/private" not in json.dumps(context)


def test_metric_methods_never_replace_the_actual_frozen_rtl_hash(archive):
    before, after = archive("origin"), archive("variant")
    (after.path / "origin/rtl/design.v").write_text("different design")
    options = {"revisions": {"sta": "v1"}, "metric_sources": {"sta_setup_wns": "sta/all"}}
    assert match_context(
        {"fingerprint": fingerprint(before, **options)},
        {"fingerprint": fingerprint(after, **options)},
    ) == ("incompatible", ["inputs_changed"])


@pytest.mark.parametrize(
    "synthetic,applicable,evaluated,expected",
    [
        (
            True,
            12,
            12,
            {"emir_ir_drop_ratio": "emir_synthetic", "emir_em_violation_count": "emir_synthetic"},
        ),
        (False, 0, 0, {"emir_em_violation_count": "emir_unqualified"}),
        (False, 12, 8, {"emir_em_violation_count": "emir_unqualified"}),
        (False, 12, 12, {}),
    ],
)
def test_emir_must_have_technology_and_nonempty_coverage(
    archive, synthetic, applicable, evaluated, expected
):
    feature = {
        "emir": {
            "technology_is_synthetic": synthetic,
            "exploratory": False,
            "supply_coverage": {
                "total_explicit_supply_power_w": 2.5,
                "power_side_analyzed_w": 2.5,
                "incomplete_supply_power_w": 0,
            },
            "em_summary": {"applicable": applicable, "evaluated": evaluated},
        }
    }
    ws = archive("supply", emir=feature)
    assert fingerprint(ws)["unqualified"] == expected


@pytest.mark.parametrize(
    "change",
    [
        "other_temperature",
        "other_rc",
        "duplicate",
        "wrong_summary",
        "no_library",
        "ambiguous",
        "unspecified_temperature",
        "missing_count",
        "invalid_group",
    ],
)
def test_matching_counts_do_not_establish_configured_sta_coverage(archive, change):
    ws = archive("mismatch")
    path = ws.path / "sta/feature/sta.step.json"
    raw = json.loads(path.read_text())
    sta = raw["sta"]
    settings = ws.snapshot["workspaceSpec"]["parameters"]
    lib = settings["sta.liberty"]
    if change == "other_temperature":
        sta["loaded_corners"][0] = "cold_10/rc1"
    elif change == "other_rc":
        sta["loaded_corners"][1] = "hot_100/rc1"
    elif change == "duplicate":
        sta["loaded_corners"][1] = sta["loaded_corners"][0]
    elif change == "wrong_summary":
        sta["signoff_metrics"]["corners"] = [
            {"sta_corner": "hot_100/rc2"},
            {"sta_corner": "cold_m10/rc2"},
        ]
    elif change == "no_library":
        lib[0]["rc_corner"] = "other"
    elif change == "ambiguous":
        lib.append(dict(lib[0]))
    elif change == "unspecified_temperature":
        lib[0].pop("temperature")
    elif change == "missing_count":
        sta["signoff_metrics"]["coverage"]["missing_count"] = 1
    else:
        settings["sta.signoff"].append({"invalid": True})
    path.write_text(json.dumps(raw))
    context = fingerprint(ws)
    assert "corners" in context["incomplete"]
    assert context["unqualified"]["sta_setup_wns"] == "corners_incomplete"
    assert context["unqualified"]["sta_hold_wns"] == "corners_incomplete"
    assert "die_area" not in context["unqualified"]


def test_no_budget_on_old_record_stays_observational_even_with_recorded_builds(archive):
    left, right = archive("old"), archive("new")
    left.started.pop("execution_budget")
    assert match_context(_read(left), _read(left)) == ("observational", ["tools_incomplete"])
    assert match_context(_read(left), _read(right)) == ("observational", ["tools_incomplete"])
    left.flow["build_commit"] = "f" * 40
    assert compatibility(_read(left), _read(right)) == "incompatible"


@pytest.mark.parametrize(
    "key,value",
    [
        ("threads", 12),
        ("max_parallel_steps", 1),
        ("parallel_enabled", False),
        ("explicit_threads", False),
    ],
)
def test_change_of_controller_limits_blocks_single_change_attribution(archive, key, value):
    from chipcompiler.analysis.quality.comparison import compare

    def point(name, setup, knob):
        ws = archive(name)
        if name == "trial":
            ws.started["execution_budget"][key] = value
        return {
            **_read(ws),
            "workspaceId": name,
            "workspaceRevision": ws.revision,
            "metrics": {"sta_setup_wns": setup},
            "parameters": {"timing_opt.hold_margin": knob},
            "parametersComplete": True,
            "states": {
                "execution": "completed",
                "gate": "passed",
                "evidence": "complete",
                "delivery": "ready",
                "eligibility": "candidate",
            },
        }

    report = compare(
        point("base", 0, 0.1),
        [point("trial", 0.4, 0.05)],
        baseline_id="trial",
        objectives=["sta_setup_wns"],
        constraints=[],
    )
    assert report["match"] == "incompatible"
    assert report["parameterChangeCount"] == 1
    assert report["points"][1]["status"] == "excluded"
    assert not report["experiments"]


@pytest.mark.parametrize(
    "key",
    [
        "placement:place.num_threads",
        "legalization:legalization.num_threads",
        "rcx.thread_num",
        "route.RT.-thread_number",
        "db.thread_number",
        "sta.max_parallel_corners",
    ],
)
def test_actual_tool_specific_thread_limits_are_part_of_identity(archive, key):
    base, trial = archive("base"), archive("trial")
    first = {"fingerprint": fingerprint(base, effective_parameters={key: 1})}
    second = {"fingerprint": fingerprint(trial, effective_parameters={key: 2})}
    assert compatibility(first, second) == "incompatible"


@pytest.mark.parametrize(
    "field", ["wrong_attempt", "wrong_tool", "wrong_run", "inherited", "skipped"]
)
def test_rerun_never_certifies_an_inherited_prefix(archive, field):
    from chipcompiler.analysis.quality.comparison.provenance import execution_budget

    full, suffix = archive("full"), archive("suffix")
    for ws in (full, suffix):
        ws.flow.pop("build_commit")
        path = ws.path / "log/recorded.events.jsonl"
        events = [json.loads(row) for row in path.read_text().splitlines()]
        events[0]["data"]["build_commit"] = "d" * 40
        if ws is suffix:
            if field == "wrong_attempt":
                events[1]["data"]["active_generation_id"] = "unrelated"
            elif field == "wrong_tool":
                events[1]["tool"] = "other"
            elif field == "wrong_run":
                events[1]["run_id"] = "other"
            elif field == "inherited":
                events[0]["data"]["steps"] = ["power_analysis"]
            else:
                events[1]["event"] = "step.skipped"
        path.write_text("\n".join(map(json.dumps, events)))
    assert full.executed_steps == {"sta", "power_analysis"}
    assert suffix.executed_steps == {"power_analysis"}
    assert execution_budget(full) == full.started["execution_budget"]
    assert execution_budget(suffix) is None
    assert "build" not in fingerprint(suffix)["parts"]["tools"]
    assert match_context(_read(full), _read(suffix)) == ("observational", ["tools_incomplete"])
    suffix.started["build_commit"] = "c" * 40
    assert compatibility(_read(full), _read(suffix)) == "incompatible"
    suffix.started["build_commit"] = full.started["build_commit"]
    suffix.started["execution_budget"]["threads"] += 1
    assert compatibility(_read(full), _read(suffix)) == "incompatible"


def test_same_display_version_different_checkout_and_no_live_fallback(archive, monkeypatch):
    base, trial = archive("base"), archive("trial")
    for item in (base, trial):
        item.flow.pop("build_commit")
        item.flow.pop("tools")
        item.started["build_commit"] = "d" * 40
    trial.started["build_commit"] = "e" * 40
    monkeypatch.setenv("ECC_THREADS", "77")
    monkeypatch.setattr(
        "chipcompiler.utility.version.build_commit", lambda: pytest.fail("live probe")
    )
    assert compatibility(_read(base), _read(trial)) == "incompatible"
    trial.started["build_commit"] = base.started["build_commit"]
    assert match_context(_read(base), _read(trial)) == ("observational", ["tools_incomplete"])
    trial.started["build_commit"] = "unavailable"
    assert compatibility(_read(base), _read(trial)) == "observational"


def _seal_prefix(root, producer):
    """Replace the fixture's empty manifest with a genuinely committed response."""
    from chipcompiler.data.handshake.messages import DesignFiles, ResponseStatus, StepResponse
    from chipcompiler.storage.artifacts.handshake import write_response
    from chipcompiler.storage.generation.store import GenerationStore

    folder = root / "sta"
    state = json.loads((folder / "state.json").read_text())
    attempt = state["active_generation_id"]
    (folder / ".generations").rename(folder / "old-stub")
    store = GenerationStore(folder, "sta")
    staging = store.prepare_staging(attempt)
    output = "output/placed.def.gz"
    (staging / "output").mkdir()
    (staging / output).write_bytes(b"committed")
    write_response(
        staging,
        StepResponse(
            step="sta",
            tool=state["tool"],
            attempt_id=attempt,
            status=ResponseStatus.SUCCESS,
            design=DesignFiles(def_=producer / "sta" / output),
            design_states=frozenset(),
            outputs={},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )
    digest = store.commit_generation(attempt).head.manifest_sha256
    state["manifest_sha256"] = digest
    (folder / "state.json").write_text(json.dumps(state))
    for path in (root / "home/flow.json", root / "home/engineering-snapshot.json"):
        doc = json.loads(path.read_text())
        doc.get("flow", doc)["steps"][0]["manifest_sha256"] = digest
        path.write_text(json.dumps(doc))


def _continuation(archive, name, change=None):
    from chipcompiler.data.signoff.evidence import (
        UPSTREAM_PROVENANCE_FILENAME,
        UPSTREAM_PROVENANCE_SCHEMA_VERSION,
    )

    ws = archive(name)
    producer = ws.path.parent / "baseline"
    _seal_prefix(ws.path, producer)
    ws.flow.pop("build_commit")
    ws.flow.pop("tools")
    ws.entry.update(
        source_workspace_id="baseline",
        branch_from={"source_workspace_id": "baseline", "source_step": "power_analysis"},
    )
    ws.project["workspaces"] = [{"workspace_id": "baseline"}, {"workspace_id": name}]
    start, first, last = [
        json.loads(row) for row in (ws.path / "log/recorded.events.jsonl").read_text().splitlines()
    ]
    start["data"].update(
        build_commit="c" * 40, tool_identity_schema=1, tools={"route_engine": "d" * 64}
    )
    old = json.loads(json.dumps(start))
    old["run_id"] = first["run_id"] = "prior"
    start["data"]["steps"] = ["power_analysis"]
    previous = ws.steps[0]
    inherited = {
        key: previous[key]
        for key in ("state", "directory", "active_generation_id", "manifest_sha256")
    }
    inherited["source_workspace_id"] = "baseline"
    if change is not None:
        change(old["data"], first, inherited)
    doc = {
        "schema_version": UPSTREAM_PROVENANCE_SCHEMA_VERSION,
        "source_workspace_id": "baseline",
        "source_workspace_path": str(producer),
        "branch_step": "power_analysis",
        "entry_step": "power_analysis",
        "mode": "continuation",
        "inherited_steps": {"sta": inherited},
        "lineage_chain": [
            {
                "workspace_id": "baseline",
                "workspace_path": str(producer),
                "branch_step": "power_analysis",
                "mode": "continuation",
            }
        ],
    }
    (ws.path / "home" / UPSTREAM_PROVENANCE_FILENAME).write_text(json.dumps(doc))
    (ws.path / "log/prior.events.jsonl").write_text("\n".join(map(json.dumps, [old, first])))
    (ws.path / "log/recorded.events.jsonl").write_text("\n".join(map(json.dumps, [start, last])))
    return ws


def test_fork_keeps_verified_context_with_a_matching_immutable_prefix(archive):
    from chipcompiler.analysis.quality.comparison.provenance import covered_start, execution_budget

    base, fork = archive("baseline"), _continuation(archive, "fork")
    base.flow.pop("build_commit")
    base.flow.pop("tools")
    base.started.update(
        build_commit="c" * 40, tool_identity_schema=1, tools={"route_engine": "d" * 64}
    )
    assert fork.executed_steps == {"power_analysis"}
    assert set(fork.inherited_starts) == {"sta"}
    assert covered_start(fork) == fork.started
    assert execution_budget(fork) == base.started["execution_budget"]
    assert match_context(_read(base), _read(fork)) == ("verified", [])
    assert fork.unchanged() and base.unchanged()


@pytest.mark.parametrize(
    "fault",
    [
        "source_path",
        "branch_step",
        "mode",
        "duplicate",
        "missing_path",
        "foreign_root",
        "legacy",
        "missing_response",
        "damaged_response",
        "missing_output",
        "linked_output",
        "truncated_output",
    ],
)
def test_invalid_prefix_is_not_certified_by_the_suffix_run(archive, fault):
    from chipcompiler.analysis.quality.comparison.provenance import covered_start, execution_budget
    from chipcompiler.data.signoff.evidence import upstream_provenance_path

    ws = _continuation(archive, "fork")
    path = upstream_provenance_path(ws.path)
    doc = json.loads(path.read_text())
    hop = doc["lineage_chain"][-1]
    sealed = ws.path / "sta/.generations" / ws.steps[0]["active_generation_id"]
    if fault == "source_path":
        doc["source_workspace_path"] = str(ws.path.parent / "foreign")
    elif fault == "branch_step":
        hop["branch_step"] = "sta"
    elif fault == "mode":
        hop["mode"] = "bounded"
    elif fault == "duplicate":
        doc["lineage_chain"].append(hop)
    elif fault == "missing_path":
        del hop["workspace_path"]
    elif fault == "foreign_root":
        doc["source_workspace_path"] = hop["workspace_path"] = str(ws.path.parent / "foreign")
    elif fault == "legacy":
        del doc["inherited_steps"]["sta"]["manifest_sha256"]
    elif fault in ("missing_response", "damaged_response"):
        response = sealed / "rsp.json"
        original = response.read_bytes()
        sealed.chmod(0o755)
        response.unlink()
        (ws.path / "sta/rsp.json").write_bytes(original)
        if fault == "damaged_response":
            response.write_bytes(original.replace(b"baseline", b"modified"))
    else:
        output = sealed / "output/placed.def.gz"
        output.parent.chmod(0o755)
        output.unlink()
        if fault == "linked_output":
            other = ws.path / "other"
            other.write_bytes(b"committed")
            output.symlink_to(other)
        elif fault == "truncated_output":
            output.write_bytes(b"half")
    path.write_text(json.dumps(doc))
    assert ws.inherited_starts == {}
    assert not covered_start(ws)
    assert execution_budget(ws) is None
    assert "tools" in fingerprint(ws)["incomplete"]


@pytest.mark.parametrize(
    "change",
    [
        lambda start, event, record: start["execution_budget"].update(threads=9),
        lambda start, event, record: start["execution_budget"].update(max_parallel_steps=9),
        lambda start, event, record: start.update(build_commit="b" * 40),
        lambda start, event, record: start.update(tool_identity_schema=2),
        lambda start, event, record: start["tools"].update(route_engine="a" * 64),
        lambda start, event, record: start.update(process_identity={"pdk_sha256": "d" * 64}),
        lambda start, event, record: event["data"].update(active_generation_id="foreign"),
        lambda start, event, record: record.update(manifest_sha256="e" * 64),
        lambda start, event, record: record.update(source_workspace_id="external"),
    ],
)
def test_suffix_receipt_cannot_overwrite_unverified_or_changed_history(archive, change):
    from chipcompiler.analysis.quality.comparison.provenance import covered_start, execution_budget

    fork = _continuation(archive, "fork", change)
    assert not covered_start(fork)
    assert execution_budget(fork) is None
    assert "tools" in fingerprint(fork)["incomplete"]


@pytest.mark.parametrize(
    "alter",
    [
        lambda previous, *_: previous["execution_budget"].update(threads=7),
        lambda previous, *_: previous.update(build_commit="f" * 40),
        lambda previous, *_: previous["tools"].update(route_engine="a" * 64),
    ],
)
def test_forks_with_identical_suffixes_still_reject_a_known_prefix_change(archive, alter):
    original = _continuation(archive, "first")
    mixed = _continuation(archive, "mixed", alter)
    assert match_context(_read(original), _read(mixed)) == (
        "incompatible",
        ["tools_changed", "tools_incomplete"],
    )


def test_missing_retained_history_is_an_observation_not_a_new_build(archive):
    original, partial = _continuation(archive, "first"), _continuation(archive, "partial")
    log = partial.path / "log/prior.events.jsonl"
    previous = partial.path / "outside.jsonl"
    log.rename(previous)
    log.symlink_to(previous)
    assert match_context(_read(original), _read(partial)) == ("observational", ["tools_incomplete"])
    assert not partial.inherited_starts
