"""9T installation readiness and actionable diagnostics at the CLI boundary."""

import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.inspection import env_probe
from chipcompiler.cli.inspection.env_probe import probe_environment as real_probe_environment
from chipcompiler.data.pdk import PDK_ICS55
from chipcompiler.data.pdk.profiles import CCS, CORE, EXTRA, NLDM, STA, liberty_path, rcx_paths


@pytest.fixture
def standard(tmp_path, minimal_ics55_pdk_factory):
    return minimal_ics55_pdk_factory(tmp_path / "9T 工艺")


def verify(root, capsys, *args, status=0):
    command = ["pdk", "verify", "--root", str(root), "--json", *args]
    assert cli_main.run(command) == status
    return json.loads(capsys.readouterr().out)[-1]


@pytest.mark.parametrize("corner", ["tt_v1p2_25c", "ff_v1p32_-40c"])
@pytest.mark.parametrize("vt", ["HVT", "LVT", "SVT"])
def test_missing_single_typ_or_min_blocks_every_profile(standard, capsys, corner, vt):
    path = liberty_path(vt, corner)
    (standard / path).unlink()
    for args in ([], ["--profile", "auto"], ["--profile", "lite"]):
        record = verify(standard, capsys, *args, status=1)
        assert record["detected_pdk_profile"] is None
        assert corner not in record["available_corners"]
        assert record["missing_files"] == [str(path)]
        assert record["missing_pdk_tier"] == "ics55-9t-nldm-core"
        assert record["install_hint"] == "ecosup pdk add lite"


def test_lite_auto_and_default_standard(standard, capsys):
    for corner in STA:
        for path in NLDM[corner]:
            (standard / path).unlink()
    auto = verify(standard, capsys, "--profile", "auto")
    assert auto == verify(standard, capsys, "--profile", "lite")
    assert auto["detected_pdk_profile"] == "ics55-9t-lite"
    assert auto["available_corners"] == list(CORE)
    failed = verify(standard, capsys, status=1)
    assert failed == verify(standard, capsys, "--profile", "standard", status=1)
    assert len(failed["missing_files"]) == 6
    assert failed["missing_pdk_tier"] == "ics55-9t-nldm-sta"
    assert failed["install_hint"] == "ecosup pdk add standard"


def test_legacy_full_installation_detected_from_files(standard, capsys):
    failed = verify(standard, capsys, "--profile", "full", status=1)
    assert failed["detected_pdk_profile"] == "ics55-9t-standard"
    assert len(failed["missing_files"]) == 33
    assert failed["missing_pdk_tier"] == "ics55-9t-nldm-extra"
    assert failed["install_hint"] == "ecosup pdk add extra"
    for corner in EXTRA:
        for path in NLDM[corner]:
            (standard / path).touch()
    auto = verify(standard, capsys, "--profile", "auto")
    assert auto == verify(standard, capsys, "--profile", "full")
    assert auto["detected_pdk_profile"] == "ics55-9t-full"
    assert len(auto["available_corners"]) == 16


def test_ccs_packages_overlay_nldm_and_partial_package_fails(standard, capsys):
    for package, paths in CCS.items():
        for path in paths:
            (standard / path).touch()
        result = verify(standard, capsys)
        assert package in result["available_ccs_packages"]
        assert result["detected_pdk_profile"] == "ics55-9t-standard"
    complete = verify(standard, capsys)
    assert len(complete["available_ccs_packages"]) == 9
    assert complete["detected_pdk_extensions"] == ["ics55-9t-ccs"]
    removed = liberty_path("SVT", "ss_v0p9_125c", "ccs")
    (standard / removed).unlink()
    failed = verify(standard, capsys, status=1)
    assert failed["missing_files"] == [str(removed)]
    assert failed["missing_pdk_tier"] == "ics55-9t-ccs"
    assert failed["install_hint"] == "ecosup pdk add ccs"


def test_rcx_required_for_auto(standard, capsys):
    path = rcx_paths(PDK_ICS55(standard))[0]
    (standard / path).unlink()
    record = verify(standard, capsys, "--profile", "auto", status=1)
    assert record["missing_files"] == [str(path)]
    assert record["detected_pdk_profile"] is None


def release_checksums(root, paths, marker=" "):
    return "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()} {marker}{path.relative_to(root)}\n"
        for path in paths
    )


def test_release_integrity_covers_gds_and_liberty(standard, capsys):
    paths = [*standard.rglob("*.gds"), *standard.rglob("*.lib")]
    (standard / "release-files.sha256").write_text(release_checksums(standard, paths))
    verify(standard, capsys)
    for path in (paths[0], paths[-1]):
        path.write_text("changed")
    result = verify(standard, capsys, status=1)
    assert result["invalid_files"] == sorted(
        str(p.relative_to(standard)) for p in (paths[0], paths[-1])
    )
    assert result["detected_pdk_profile"] is None


@pytest.fixture
def split_release(standard):
    directory = standard / "sha256"
    directory.mkdir()
    base = directory / "release-files.sha256"
    ccs = directory / "release-ccs-lib-files.sha256"
    for corner in EXTRA:
        for path in NLDM[corner]:
            (standard / path).touch()
    files = [*standard.rglob("*.gds"), *standard.rglob("*.lib")]
    base.write_text(release_checksums(standard, files))

    libraries = [standard / path for paths in CCS.values() for path in paths]
    for library in libraries:
        library.touch()
    ccs.write_text(release_checksums(standard, libraries, marker="*./"))
    return base, ccs


def test_split_release_integrity(standard, split_release, capsys):
    result = verify(standard, capsys, "--profile", "full")
    assert result["status"] == "pass"
    assert result["detected_pdk_profile"] == "ics55-9t-full"
    assert result["detected_pdk_extensions"] == ["ics55-9t-ccs"]
    assert result["invalid_files"] == []

    changed = [
        NLDM[CORE[0]][0],
        next(standard.rglob("*.gds")).relative_to(standard),
        liberty_path("SVT", CORE[0], "ccs"),
    ]
    for path in changed:
        (standard / path).write_text("changed")
    result = verify(standard, capsys, status=1)
    assert result["invalid_files"] == sorted(map(str, changed))
    assert result["detected_pdk_profile"] is None


def test_split_release_requires_hashes_for_installed_ccs(standard, split_release, capsys):
    _, ccs = split_release
    ccs.unlink()
    result = verify(standard, capsys, status=1)
    assert result["invalid_files"] == sorted(str(path) for paths in CCS.values() for path in paths)


def test_ambiguous_release_manifests(standard, split_release, capsys):
    base, ccs = split_release
    (standard / base.name).write_text(base.read_text() + ccs.read_text())
    result = verify(standard, capsys, status=1)
    assert result["status"] == "incomplete"
    assert "Ambiguous" in result["reason"]


def test_ccs_manifest_requires_base(standard, split_release, capsys):
    base, ccs = split_release
    base.unlink()
    result = verify(standard, capsys, status=1)
    assert result["status"] == "incomplete"
    assert ccs.name in result["reason"] and base.name in result["reason"]


@pytest.mark.parametrize("target", ["base", "ccs"])
def test_duplicate_release_path(standard, split_release, capsys, target):
    base, ccs = split_release
    duplicate = base.read_text().splitlines()[0].replace("  ", " *./")
    with (base if target == "base" else ccs).open("a") as stream:
        stream.write(duplicate + "\n")
    result = verify(standard, capsys, status=1)
    assert result["status"] == "incomplete"
    assert "duplicate path" in result["reason"]


@pytest.mark.parametrize("line", ["A" * 64 + "  unused", "0" * 63 + "  unused", "0" * 64 + "  "])
def test_malformed_manifest_entry(standard, split_release, capsys, line):
    base, _ = split_release
    with base.open("a") as stream:
        stream.write(line + "\n")
    result = verify(standard, capsys, status=1)
    assert result["status"] == "incomplete"
    assert "invalid SHA-256 entry" in result["reason"]


@pytest.mark.parametrize("model,addition", [("nldm", "extra"), ("ccs", "ccs")])
def test_doctor_reports_selected_extension(
    standard, capsys, monkeypatch, create_cli_project, model, addition
):
    project = Path(create_cli_project(pdk_root=standard))
    path = liberty_path("SVT", "ss_v0p9_125c", model)
    with (project / "ecc.toml").open("a") as config:
        config.write(f"""
[params.sta]
signoff = [{{LOW = ["Cbest"]}}]
liberty = [{{corner = "LOW", temperature = 125, path = ["/{path}"]}}]
""")
    monkeypatch.setattr(env_probe, "ALL_COMPONENTS", ("pdk",))
    monkeypatch.setattr(env_probe, "probe_environment", real_probe_environment)
    for cmd in (["doctor"], ["pdk", "verify"]):
        assert cli_main.run([*cmd, "--project", str(project), "--json"]) == 1
        result = json.loads(capsys.readouterr().out)[-1]
        assert result["missing_files"] == [str(path)]
        assert result["install_hint"] == f"ecosup pdk add {addition}"
