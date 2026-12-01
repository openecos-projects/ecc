"""Exercise the external-design preparation contract without EDA tools."""

import os
import subprocess
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[2] / "nix/scripts/run-designs.sh"


@pytest.mark.parametrize("prepare_status", [None, 0, 7])
def test_design_preparation(tmp_path, prepare_status):
    designs = tmp_path / "design inputs"
    prepared = designs / "prepared"
    ordinary = designs / "ordinary"
    for project in (prepared, ordinary):
        project.mkdir(parents=True)
        (project / "ecc.toml").write_text("# runner fixture\n")
    pdk = tmp_path / "test pdk"
    pdk.mkdir()
    ecc = tmp_path / "fake ecc"
    ecc.write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        'if [[ "$1" == init ]]; then\n'
        '  mkdir -p "$2"\necho initialized > "$2/project.json"\nexit 0\nfi\n'
        'command=$1\nshift\nproject=""\narchive=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  case "$1" in\n'
        "    --project) project=$2; shift 2 ;;\n"
        "    --output) archive=$2; shift 2 ;;\n"
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        'if [[ "$command" == run ]]; then\n'
        '  if [[ -f "$project/prepare.sh" ]]; then test -f "$project/ready"; fi\n'
        '  echo ran > "$project/ran"\n'
        "  echo flow-log\n"
        "else\n"
        '  echo signoff > "$archive"\n'
        "fi\n"
    )
    ecc.chmod(0o755)
    if prepare_status is not None:
        (prepared / "prepare.sh").write_text(
            "#!/usr/bin/env bash\nset -eu\n"
            'test "$1" = "$EXPECTED_ECC"\n'
            'test "$ECC_PDK_ROOT" = "$EXPECTED_PDK"\n'
            "test -f ecc.toml\n"
            "test -f project.json\n"
            "echo preparation-log\n"
            "echo ready > ready\n"
            f"exit {prepare_status}\n"
        )
    output = tmp_path / "flow outputs"
    result = subprocess.run(
        [
            "bash",
            str(RUNNER),
            "--ecc",
            str(ecc),
            "--designs-dir",
            str(designs),
            "--out-root",
            str(output),
            "--pdk-root",
            "test pdk",
            "--jobs",
            "2",
        ],
        cwd=tmp_path,
        env={**os.environ, "EXPECTED_ECC": str(ecc), "EXPECTED_PDK": str(pdk)},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (prepare_status in (None, 0)), result.stdout
    assert (output / "ordinary/signoff.tar.gz").is_file()
    assert not (prepared / "ready").exists(), "preparation must only change the copied project"
    log = (output / "prepared.log").read_text()
    if prepare_status is not None:
        assert "preparation-log" in log
    if prepare_status == 7:
        assert not (output / "prepared/ran").exists()
        assert not (output / "prepared/signoff.tar.gz").exists()
        assert "FAIL prepared (preparation" in result.stdout
    else:
        assert "flow-log" in log
        assert (output / "prepared/signoff.tar.gz").is_file()
