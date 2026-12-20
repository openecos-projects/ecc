import pytest

from chipcompiler.tools.klayout_tool.viewer import view_gds


@pytest.mark.parametrize("status", [0, 8])
def test_view_gds_waits_for_the_foreground_viewer(monkeypatch, tmp_path, status):
    gds = tmp_path / "design file.gds"
    gds.write_bytes(b"gds")
    viewer = tmp_path / "klayout"
    viewer.write_text(f'#!/bin/sh\nprintf "%s" "$1" > "$1.opened"\nexit {status}\n')
    viewer.chmod(0o755)
    monkeypatch.setenv("KLAYOUT_BIN", str(viewer))
    if status:
        with pytest.raises(RuntimeError, match=f"KLayout exited with status {status}"):
            view_gds(gds)
    else:
        view_gds(gds)
    assert (tmp_path / "design file.gds.opened").read_text() == str(gds)
