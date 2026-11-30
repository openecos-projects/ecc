from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc.eccdb_module import EccDbModule


@pytest.mark.parametrize("min_contents", ["min model", "", None])
def test_timing_model_validates_both_views_before_publishing(tmp_path, min_contents):
    native = Mock()
    work_dir = tmp_path / "work"
    characterizer = work_dir / "timing_characterizer"
    characterizer.mkdir(parents=True)
    source_min = characterizer / "top_min.lib"
    source_min.write_text("stale")
    destination = tmp_path / "handoff" / "model.lib"
    destination_min = destination.with_name("model_min.lib")

    def extract(_config, options):
        assert options["extract_lib"] is True
        assert Path(options["temp_directory_path"]) == work_dir
        assert not source_min.exists()
        (characterizer / "top_max.lib").write_text("max model")
        if min_contents is not None:
            source_min.write_text(min_contents)

    native.run_sta.side_effect = extract
    module = EccDbModule(native)
    kwargs = {
        "output_lib_path": destination,
        "output_min_lib_path": destination_min,
        "output_dir": work_dir,
        "design_name": "top",
    }
    if min_contents:
        module.write_timing_model(**kwargs)
        assert (destination.read_text(), destination_min.read_text()) == (
            "max model",
            min_contents,
        )
    else:
        with pytest.raises(RuntimeError, match="top_min.lib"):
            module.write_timing_model(**kwargs)
        assert not destination.exists() and not destination_min.exists()
    native.run_sta.assert_called_once()


def test_timing_model_requires_design_name(tmp_path):
    native = Mock()
    with pytest.raises(ValueError, match="design_name"):
        EccDbModule(native).write_timing_model(tmp_path / "model.lib")
    native.run_sta.assert_not_called()
