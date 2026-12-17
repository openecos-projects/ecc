import gzip
from types import SimpleNamespace

from chipcompiler.engine.step.artifact_publication import publish_step_artifacts
from scripts.regression.placement.common import read_debug


def test_preserve_relative_debug_names_and_legacy_read(tmp_path):
    for name in ("a", "b"):
        path = tmp_path / "data" / name / "snapshot.json"
        path.parent.mkdir(parents=True)
        path.write_text(f'{{"name":"{name}"}}')
        assert read_debug(tmp_path, f"{name}/snapshot.json") == {"name": name}
    publish_step_artifacts(SimpleNamespace(directory=tmp_path, name="diff_sizing"))
    for name in ("a", "b"):
        assert not (tmp_path / "data" / name / "snapshot.json").exists()
        assert read_debug(tmp_path, f"{name}/snapshot.json") == {"name": name}


def test_routing_archive_keeps_only_paired_maps_and_directions(tmp_path):
    early = tmp_path / "data/rt/rt_temp_directory/early_router"
    early.mkdir(parents=True)
    (early / "route.guide").write_text(
        "wire 0 0 0 0 a b c d M1\nwire 1 0 1 3 a b c d M1\nwire 0 1 3 1 a b c d M1\n"
    )
    (early / "rt.log").write_text("native")
    for name in ("net_map_M1.csv", "supply_map_M1.csv", "net_map_M2.csv", "gcell.info"):
        (early / name).write_text("1,2")
    publish_step_artifacts(SimpleNamespace(directory=tmp_path, name="placement"))
    routing = tmp_path / "feature/routing"
    assert sorted(p.name for p in routing.iterdir()) == [
        "gcell.info.gz",
        "layer_directions.json.gz",
        "net_map_M1.csv.gz",
        "supply_map_M1.csv.gz",
    ]
    assert b'"M1": "vertical"' in gzip.decompress(
        (routing / "layer_directions.json.gz").read_bytes()
    )
    assert (tmp_path / "log/rt.log").read_text() == "native"
    for moved in ("rt.log", "gcell.info", "net_map_M1.csv", "supply_map_M1.csv"):
        assert not (early / moved).exists()
    assert (early / "net_map_M2.csv").is_file()
    assert (early / "route.guide").is_file()
