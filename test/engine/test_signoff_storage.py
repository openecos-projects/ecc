import gzip
import json
from pathlib import Path

import pytest

from test.test_signoff_package import _make_engine_flow, _make_signoff_workspace


@pytest.mark.parametrize("compressed", [False, True])
def test_each_corner_has_one_sdf_and_a_matching_spef(tmp_path, compressed):
    root = _make_signoff_workspace(tmp_path)
    sdf = root / "sta_ecc/report/MAX_125/RCworst/gcd.sdf"
    sdf.write_bytes(b"delay")
    spef = root / "rcx_ecc/output/gcd_RCworst_125C.spef"
    if compressed:
        for original in (spef, sdf):
            original.with_name(original.name + ".gz").write_bytes(
                gzip.compress(original.read_bytes())
            )
        spef.unlink()
    suffix = ".gz" if compressed else ""
    result = _make_engine_flow(root).collect_signoff_package()
    assert result.ok
    package = Path(result.package_dir)
    summary = json.loads((package / "summary.json").read_text())
    published = package / summary["sta_matrix"][0]["sdf"]
    assert published == package / ("final/timing/sta/MAX_125/RCworst/report/gcd.sdf" + suffix)
    assert list(package.rglob("*.sdf*")) == [published]
    assert list(package.rglob("*.spef*")) == [package / "final/timing/spef" / (spef.name + suffix)]
