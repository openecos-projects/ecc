from types import SimpleNamespace

import pytest

from chipcompiler.engine.snapshot.projections import collect_workspace_projections


@pytest.mark.parametrize("has_named_image", [False, True])
def test_projects_eccdb_layout_artifacts(tmp_path, has_named_image):
    step = "pre_floorplan"
    directory = "02_pre_floorplan_ecc"
    output = tmp_path / directory / "output"
    output.mkdir(parents=True)
    (output / "design.edb").touch()
    (output / "thumbnail.png").touch()
    named_image = f"gcd_{step}.png"
    if has_named_image:
        (output / named_image).touch()
    workspace = SimpleNamespace(
        directory=tmp_path,
        design=SimpleNamespace(name="gcd"),
        flow=SimpleNamespace(
            data={
                "steps": [{"name": step, "tool": "ecc", "state": "Success", "directory": directory}]
            }
        ),
    )

    artifacts = collect_workspace_projections(workspace, "default")["artifacts"]

    assert {
        (artifact["kind"], artifact["availability"], artifact["reference"], artifact["stepId"])
        for artifact in artifacts
        if artifact["kind"].startswith("layout_")
    } == {
        (
            "layout_image",
            "available",
            f"{directory}/output/{named_image if has_named_image else 'thumbnail.png'}",
            step,
        ),
        ("layout_geometry", "available", f"{directory}/output/design.edb", step),
    }
