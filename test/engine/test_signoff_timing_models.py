import json
from pathlib import Path

import pytest

from chipcompiler.engine.signoff import SignoffPackageOptions
from test.test_signoff_package import _make_engine_flow, _make_signoff_workspace, _write


def _timing_models(stem: str = "gcd") -> dict[str, str]:
    files = {}
    models = []
    for corner, temperature, rc in [("TYP", 25, "TYPICAL"), ("MAX", 125, "RCworst")]:
        directory = f"{corner}_{temperature}/{rc}"
        path, min_path = f"{directory}/{stem}.lib", f"{directory}/{stem}_min.lib"
        files[path], files[min_path] = f"{corner} max", f"{corner} min"
        models.append(
            {
                "corner": corner,
                "temperature": temperature,
                "rc_corner": rc,
                "path": path,
                "min_path": min_path,
            }
        )
    files["manifest.json"] = json.dumps({"schema_version": 2, "models": models})
    return files


@pytest.mark.parametrize("materialize", [False, True])
def test_signoff_package_includes_per_scenario_macro_models(tmp_path, materialize):
    workspace = _make_signoff_workspace(tmp_path)
    models = _timing_models()
    for relative, content in models.items():
        _write(workspace / "harden_ecc/output/timing_models" / relative, content)
    result = _make_engine_flow(workspace).collect_signoff_package(
        SignoffPackageOptions(materialize=materialize)
    )
    assert result.ok
    target = Path(result.package_dir) / "harden/timing_models"
    if materialize:
        assert {
            path.relative_to(target).as_posix(): path.read_text()
            for path in target.rglob("*")
            if path.is_file()
        } == models
    else:
        assert not target.exists()


def test_pad_ring_delivery_metadata(tmp_path):
    workspace = _make_signoff_workspace(tmp_path)
    floorplan = workspace / "config/floorplan_ecc.json"
    _write(floorplan, json.dumps({"io_placer": {"mode": "io_cell"}}))
    flow = _make_engine_flow(workspace)
    flow.workspace.config["floorplan"] = floorplan
    result = flow.collect_signoff_package(SignoffPackageOptions(materialize=True))
    assert result.ok
    root = Path(result.package_dir)
    summary = json.loads((root / "summary.json").read_text())
    manifest = json.loads((root / "manifest.json").read_text())
    assert summary["harden"]["delivery_kind"] == manifest["delivery_kind"] == "chip_top_padring"
    assert any("reference only" in warning for warning in summary["warnings"])
