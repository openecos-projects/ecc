"""Package only verified design and timing evidence from a successful run."""

import json
import shutil
from pathlib import Path

from chipcompiler.engine.signoff import SignoffPackageOptions
from chipcompiler.storage.generation.store import GenerationStore
from test.test_signoff_package import _make_engine_flow, _make_signoff_workspace


def test_lec_checks_exported_generation_when_materialized_filler_matches(tmp_path):
    workspace = _make_signoff_workspace(tmp_path)
    filler = workspace / "filler_ecc"
    store = GenerationStore(filler, "filler")
    staged = store.prepare_staging("first")
    shutil.copytree(filler / "output", staged / "output", dirs_exist_ok=True)
    (staged / "output/gcd_filler.v.gz").write_bytes(b"changed")
    store.commit_generation("first")

    result = _make_engine_flow(workspace).collect_signoff_package(
        SignoffPackageOptions(archive=False, materialize=False)
    )

    assert not result.ok
    assert any(
        issue.required and "differs from the LEC-proven gate" in issue.reason
        for issue in result.issues
    )


def test_package_excludes_reports_outside_published_sta_corners(tmp_path):
    workspace = _make_signoff_workspace(tmp_path)
    manifest = workspace / "sta_ecc/feature/sta_published_corners.json"
    manifest.write_text(json.dumps({"schema_version": 1, "corners": ["MIN_25/Cbest"]}))

    result = _make_engine_flow(workspace).collect_signoff_package(
        SignoffPackageOptions(archive=False)
    )

    assert not result.ok
    assert any(issue.required and "was not published" in issue.reason for issue in result.issues)
    assert not list(Path(result.package_dir).rglob("MAX_125/RCworst/*/qor_summary.rpt"))
    assert not list(Path(result.package_dir).rglob("MAX_125/RCworst/qor_summary.rpt"))
