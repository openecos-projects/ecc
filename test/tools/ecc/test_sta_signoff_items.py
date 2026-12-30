"""STA corner items: where each corner's SPEF comes from and which corners run."""

import json
from pathlib import Path

import pytest

from chipcompiler.data import PDK, OriginDesign, Workspace
from chipcompiler.data.handshake import load_request
from chipcompiler.data.types import AnalysisData
from chipcompiler.tools.ecc import runner as ecc_runner
from test.flow_fixture import step_fields
from test.tools.ecc.sta_requests import sta_config, sta_step_with_request


def test_sta_signoff_items_use_top_module_for_rcx_spef(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    sta_config = config_dir / "sta_ecc.json"
    rcx_config = config_dir / "rcx_ecc.json"
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125, "path": ["max.lib"]}],
                "signoff": [{"MAX": ["Cworst"]}],
            }
        )
    )
    rcx_config.write_text(json.dumps({"output": str(tmp_path / "rcx_ecc" / "data")}))
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project_gcd_ws_0002", top_module="gcd"),
        config={"sta": sta_config, "rcx": rcx_config},
    )
    step = sta_step_with_request(
        tmp_path, {AnalysisData.PARASITICS: "rcx_ecc"}, spefs=("gcd_Cworst_125C.spef",)
    )

    items = ecc_runner.collect_sta_signoff_items(workspace, step)

    assert items[0]["spef_file"] == str(tmp_path / "rcx_ecc" / "output" / "gcd_Cworst_125C.spef")

    compressed = Path(items[0]["spef_file"] + ".gz")
    compressed.parent.mkdir(parents=True, exist_ok=True)
    compressed.write_bytes(b"compressed")
    step = sta_step_with_request(
        tmp_path, {AnalysisData.PARASITICS: "rcx_ecc"}, spefs=(compressed.name,)
    )
    assert ecc_runner.collect_sta_signoff_items(workspace, step)[0]["spef_file"] == str(compressed)


def test_sta_entry_workspace_uses_declared_spef(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    sta_config = config_dir / "sta_ecc.json"
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125, "path": ["max.lib"]}],
                "signoff": [{"MAX": ["Cworst"]}],
            }
        )
    )
    declared_spef = tmp_path / "origin" / "gcd.spef"
    declared_spef.parent.mkdir()
    declared_spef.write_text("*SPEF\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        config={"sta": sta_config},
    )
    workspace.pdk.spef = declared_spef
    # An STA-entry flow has no RCX step upstream.
    step = sta_step_with_request(tmp_path, {})

    items = ecc_runner.collect_sta_signoff_items(workspace, step)

    assert [item["spef_file"] for item in items] == [str(declared_spef)]
    workspace.pdk.spef = None
    with pytest.raises(ValueError, match="no parasitics"):
        ecc_runner.collect_sta_signoff_items(workspace, step)


def test_derived_sta_workspace_reads_the_rcx_outputs_it_inherited(tmp_path):
    from chipcompiler.data.handshake import missing_design_data

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    sta_config = config_dir / "sta_ecc.json"
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125, "path": ["max.lib"]}],
                "signoff": [{"MAX": ["Cworst"]}],
            }
        )
    )
    # Derived with --from sta: the ledger dropped RCX, the copy kept its outputs.
    spef = tmp_path / "19_rcx_ecc" / "output" / "gcd_Cworst_125C.spef"
    spef.parent.mkdir(parents=True)
    spef.write_text("*SPEF\n", encoding="utf-8")
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "sta",
                        "tool": "ecc",
                        "state": "Unstart",
                        **step_fields("sta", "ecc"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        config={"sta": sta_config},
    )
    workspace.flow.path = tmp_path / "home" / "flow.json"
    step = sta_step_with_request(tmp_path, {})

    items = ecc_runner.collect_sta_signoff_items(workspace, step)

    assert [item["spef_file"] for item in items] == [str(spef)]
    assert step.directory is not None
    request = load_request(step.directory)
    assert AnalysisData.PARASITICS not in missing_design_data(request, step, declared_spef=None)


def _signoff_workspace(tmp_path, signoff=None):
    config_path = tmp_path / "config" / "sta_ecc.json"
    config_path.parent.mkdir()
    config = sta_config()
    if signoff is not None:
        config["signoff"] = [signoff]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(name="ics55", version="v2", spef=tmp_path / "design.spef"),
    )


def test_default_sta_signoff_items_follow_pdk_order_and_temperature(tmp_path, ics55_signoff):
    workspace = _signoff_workspace(tmp_path)

    step = sta_step_with_request(tmp_path, {})
    items = ecc_runner.collect_sta_signoff_items(workspace, step)

    assert [
        (item["corner"], item["temperature"], item["rcx_corner"]) for item in items
    ] == ics55_signoff


def test_sta_signoff_override_replaces_pdk_defaults(tmp_path):
    signoff = {
        "MAX": ["Cworst", "RCworst"],
        "WCL": ["Cworst", "RCworst"],
        "TYP": ["TYPICAL"],
        "MIN": ["Cworst", "RCworst", "Cbest", "RCbest"],
        "ML": ["Cbest", "RCbest"],
    }
    workspace = _signoff_workspace(tmp_path, signoff)

    step = sta_step_with_request(tmp_path, {})
    items = ecc_runner.collect_sta_signoff_items(workspace, step)

    assert [(item["corner"], item["rcx_corner"]) for item in items] == [
        (corner, rc) for corner, rcs in signoff.items() for rc in rcs
    ]
    assert {item["corner"]: item["temperature"] for item in items} == {
        "MAX": 125,
        "WCL": -40,
        "TYP": 25,
        "MIN": -40,
        "ML": 125,
    }


def test_sta_uses_macro_library_for_the_same_rc_corner(tmp_path):
    sta_config = tmp_path / "config" / "sta_ecc.json"
    sta_config.parent.mkdir()
    common = {"corner": "MIN", "temperature": -40, "path": ["std.lib", "io.lib"]}
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [
                    common,
                    {
                        **common,
                        "rc_corner": "Cbest",
                        "path": ["std.lib", "io.lib", "macro_cbest.lib"],
                        "min_path": ["macro_cbest_min.lib"],
                    },
                ],
                "signoff": [{"MIN": ["Cbest", "RCworst"]}],
            }
        )
    )
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="top"))
    step = sta_step_with_request(
        tmp_path,
        {AnalysisData.PARASITICS: "rcx_ecc"},
        spefs=("top_Cbest_m40C.spef", "top_RCworst_m40C.spef"),
    )
    assert ecc_runner.collect_sta_signoff_items(workspace, step) == [
        {
            "corner": "MIN",
            "temperature": -40,
            "rcx_corner": "Cbest",
            "liberty_files": ["std.lib", "io.lib", "macro_cbest.lib"],
            "min_liberty_files": ["macro_cbest_min.lib"],
            "spef_file": str(tmp_path / "rcx_ecc/output/top_Cbest_m40C.spef"),
        },
        {
            "corner": "MIN",
            "temperature": -40,
            "rcx_corner": "RCworst",
            "liberty_files": ["std.lib", "io.lib"],
            "min_liberty_files": [],
            "spef_file": str(tmp_path / "rcx_ecc/output/top_RCworst_m40C.spef"),
        },
    ]


def test_sta_names_missing_selected_sta_package(tmp_path):
    config = sta_config(signoff=[{"WCL": ["Cworst"]}])
    group = next(group for group in config["liberty"] if group["corner"] == "WCL")
    group["path"] = [str(tmp_path / path.lstrip("/")) for path in group["path"]]
    config_path = tmp_path / "config" / "sta_ecc.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps(config))
    workspace = Workspace(directory=tmp_path, pdk=PDK(spef=tmp_path / "design.spef"))
    step = sta_step_with_request(tmp_path, {})
    with pytest.raises(ValueError, match="ics55-9t-nldm-sta.*ecosup pdk add standard"):
        ecc_runner.collect_sta_signoff_items(workspace, step)
