import json
import tomllib

import pytest
import tomli_w

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.timing_template import SDC_INPUT_FILENAME, SDC_INPUT_TEMPLATE
from chipcompiler.project.manifest_write import manifest_workspace_entry


def _records(capsys, plain_records):
    return plain_records(capsys.readouterr().out)


def _manifest_project(tmp_path, monkeypatch):
    project_dir = tmp_path / "project"
    assert cli_main.run(["init", str(project_dir)]) == 0
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )
    return project_dir


def _manifest(project_dir):
    return json.loads((project_dir / "project.json").read_text())


def _run_project(project_dir, *args):
    assert cli_main.run(["project", *args, "--project", str(project_dir), "--plain"]) == 0


def test_project_set_and_show_design_resource(capsys, create_cli_project, plain_records):
    project_dir = create_cli_project()

    rc = cli_main.run(
        ["project", "set", "design.def", "inputs/gcd.def", "--project", project_dir, "--plain"]
    )

    assert rc == 0
    assert _records(capsys, plain_records) == [
        {
            "project_field": "design.def",
            "value": "inputs/gcd.def",
            "status": "set",
            "source": "ecc.toml",
        }
    ]

    rc = cli_main.run(["project", "show", "design.def", "--project", project_dir, "--plain"])

    assert rc == 0
    assert _records(capsys, plain_records)[0]["value"] == "inputs/gcd.def"


def test_project_rtl_list_replacement_and_incremental_changes(
    capsys, create_cli_project, plain_records
):
    project_dir = create_cli_project()

    rc = cli_main.run(
        [
            "project",
            "set",
            "design.rtl",
            "rtl/gcd.sv",
            "rtl/alu.sv",
            "--project",
            project_dir,
            "--plain",
        ]
    )
    assert rc == 0
    assert _records(capsys, plain_records)[0]["value"] == '["rtl/gcd.sv", "rtl/alu.sv"]'

    rc = cli_main.run(
        ["project", "add", "design.rtl", "rtl/fifo.sv", "--project", project_dir, "--plain"]
    )
    assert rc == 0
    assert (
        _records(capsys, plain_records)[0]["value"] == '["rtl/gcd.sv", "rtl/alu.sv", "rtl/fifo.sv"]'
    )

    rc = cli_main.run(
        ["project", "remove", "design.rtl", "rtl/alu.sv", "--project", project_dir, "--plain"]
    )
    assert rc == 0
    assert _records(capsys, plain_records)[0]["value"] == '["rtl/gcd.sv", "rtl/fifo.sv"]'


def test_project_set_rejects_unknown_field(capsys, create_cli_project, plain_records):
    project_dir = create_cli_project()

    rc = cli_main.run(
        ["project", "set", "design.unknown", "value", "--project", project_dir, "--plain"]
    )

    assert rc == 1
    assert _records(capsys, plain_records) == [
        {"kind": "error", "error": "unknown_project_field", "key": "design.unknown"}
    ]


def test_project_set_syncs_manifest_base_design(tmp_path, monkeypatch):
    project_dir = _manifest_project(tmp_path, monkeypatch)
    values = tomllib.loads(SDC_INPUT_TEMPLATE)
    values["primary_clocks"] = "create_clock -name CLK_clk -period 4 [get_ports clk]\n"
    (project_dir / "fast.tcl").write_text(tomli_w.dumps(values))
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (pdk / "VERSION").write_text("ics55-v2\n")

    _run_project(project_dir, "set", "design.top", "gcd_top")
    _run_project(project_dir, "set", "design.sdc", "fast.tcl")
    _run_project(project_dir, "set", "pdk.root", str(pdk))

    base = _manifest(project_dir)["base_design"]
    assert base["top_module"] == "gcd_top"
    assert base["frequency_mhz"] == 250.0
    assert base["pdk_root"] == str(pdk)


def test_project_rtl_changes_sync_manifest_base_design(tmp_path, monkeypatch):
    project_dir = _manifest_project(tmp_path, monkeypatch)

    _run_project(project_dir, "set", "design.rtl", "rtl/gcd.sv", "rtl/alu.sv")
    assert _manifest(project_dir)["base_design"]["rtl_list"] == [
        "rtl/gcd.sv",
        "rtl/alu.sv",
    ]

    _run_project(project_dir, "add", "design.rtl", "rtl/fifo.sv")
    assert _manifest(project_dir)["base_design"]["rtl_list"] == [
        "rtl/gcd.sv",
        "rtl/alu.sv",
        "rtl/fifo.sv",
    ]

    _run_project(project_dir, "remove", "design.rtl", "rtl/alu.sv")
    assert _manifest(project_dir)["base_design"]["rtl_list"] == [
        "rtl/gcd.sv",
        "rtl/fifo.sv",
    ]


def test_project_unset_syncs_manifest_base_design(tmp_path, monkeypatch):
    project_dir = _manifest_project(tmp_path, monkeypatch)

    _run_project(project_dir, "set", "design.def", "inputs/top.def")
    assert _manifest(project_dir)["base_design"]["origin_def"] == "inputs/top.def"

    _run_project(project_dir, "unset", "design.def")
    assert _manifest(project_dir)["base_design"].get("origin_def", "") == ""


def test_project_set_repairs_stale_manifest_when_toml_is_unchanged(tmp_path, monkeypatch):
    project_dir = _manifest_project(tmp_path, monkeypatch)
    command = ("set", "design.top", "gcd_top")
    _run_project(project_dir, *command)

    document = _manifest(project_dir)
    document["base_design"]["top_module"] = "stale"
    (project_dir / "project.json").write_text(json.dumps(document))

    _run_project(project_dir, *command)
    assert _manifest(project_dir)["base_design"]["top_module"] == "gcd_top"


def test_project_set_prevents_config_layer_divergence(tmp_path, monkeypatch, capsys, plain_records):
    project_dir = _manifest_project(tmp_path, monkeypatch)
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (pdk / "VERSION").write_text("ics55-v2\n")
    (project_dir / "demo.v").write_text("module demo(input clk); endmodule\n")

    for key, value in (
        ("pdk.root", str(pdk)),
        ("design.top", "demo_top"),
        ("design.rtl", "demo.v"),
    ):
        _run_project(project_dir, "set", key, value)

    document = _manifest(project_dir)
    document["workspaces"].append(
        manifest_workspace_entry(
            "ws1",
            name="project",
            workspace_path=str(project_dir / "ws1"),
            start_step="synthesis",
            end_step="harden",
            status="not_started",
            now="2026-01-01T00:00:00+00:00",
        )
    )
    (project_dir / "project.json").write_text(json.dumps(document))
    capsys.readouterr()
    assert (
        cli_main.run(["check", "--workspace", "ws1", "--project", str(project_dir), "--plain"]) == 0
    )
    records = _records(capsys, plain_records)
    assert not [record for record in records if record.get("warning") == "config_layer_diverged"]


def test_project_set_warns_when_the_timing_input_decides_the_clock(
    tmp_path, monkeypatch, capsys, plain_records
):
    # The template's first primary clock supplies the target and frequency.
    project_dir = _manifest_project(tmp_path, monkeypatch)
    capsys.readouterr()

    for key, value in (("design.frequency_mhz", "300"), ("design.clock_port", "sys_clk")):
        rc = cli_main.run(["project", "set", key, value, "--project", str(project_dir), "--plain"])

        records = _records(capsys, plain_records)
        assert rc == 0
        assert [record.get("warning") for record in records] == [
            "timing_inputs_override_design",
            None,
        ]
        assert key in records[0]["keys"]
        assert records[0]["timing_input"] == SDC_INPUT_FILENAME
        assert (records[1]["project_field"], records[1]["status"]) == (key, "set")

    # project apply validates the whole configuration, so it needs a PDK root
    # of its own instead of one from the environment.
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (pdk / "VERSION").write_text("ics55-v2\n")
    rc = cli_main.run(
        [
            "project",
            "apply",
            "--set",
            f"pdk.root={pdk}",
            "--set",
            "design.frequency_mhz=250",
            "--project",
            str(project_dir),
            "--plain",
        ]
    )
    records = _records(capsys, plain_records)
    assert rc == 0
    assert records[0]["warning"] == "timing_inputs_override_design"
    assert records[1]["status"] == "applied"

    rc = cli_main.run(
        ["project", "set", "design.top", "gcd", "--project", str(project_dir), "--plain"]
    )
    assert rc == 0
    assert [record.get("kind") for record in _records(capsys, plain_records)] == [None]


def test_project_set_does_not_warn_without_a_timing_input(
    tmp_path, monkeypatch, capsys, plain_records
):
    project_dir = _manifest_project(tmp_path, monkeypatch)
    assert cli_main.run(["project", "unset", "design.sdc", "--project", str(project_dir)]) == 0
    capsys.readouterr()

    rc = cli_main.run(
        ["project", "set", "design.frequency_mhz", "300", "--project", str(project_dir), "--plain"]
    )

    assert rc == 0
    assert [record.get("kind") for record in _records(capsys, plain_records)] == [None]


def test_project_show_reads_nested_pdk_overrides_and_flow_fields(
    tmp_path, capsys, create_cli_project, minimal_ics55_pdk_factory, plain_records
):
    root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    for name in ("tech/custom.lef", "tech/layer.map", "gds/std.gds", "gds/io.gds"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).touch()
    project_dir = create_cli_project(pdk_root=root)

    for args in (
        ["project", "set", "pdk.overrides.tech", "tech/custom.lef"],
        ["project", "set", "pdk.overrides.mapping_file", "tech/layer.map"],
        ["project", "set", "pdk.overrides.gds", "gds/std.gds", "gds/io.gds"],
        ["project", "set", "flow.skip_steps", "post_route_lec", "emir"],
        ["project", "set", "flow.insert_steps", "lec@cts"],
        ["project", "set", "flow.lec_engine", "kepler_formal"],
        ["project", "set", "flow.max_parallel_steps", "4"],
    ):
        assert cli_main.run([*args, "--project", project_dir, "--plain"]) == 0
        capsys.readouterr()

    assert (
        cli_main.run(["project", "show", "pdk.overrides.tech", "--project", project_dir, "--plain"])
        == 0
    )
    assert _records(capsys, plain_records) == [
        {
            "project_field": "pdk.overrides.tech",
            "value": "tech/custom.lef",
            "status": "set",
            "source": "ecc.toml",
        }
    ]

    assert cli_main.run(["project", "show", "--project", project_dir, "--plain"]) == 0
    shown = {row["project_field"]: row["value"] for row in _records(capsys, plain_records)}
    assert shown["pdk.overrides.tech"] == "tech/custom.lef"
    assert shown["pdk.overrides.mapping_file"] == "tech/layer.map"
    assert shown["pdk.overrides.gds"] == '["gds/std.gds", "gds/io.gds"]'
    assert shown["flow.skip_steps"] == '["post_route_lec", "emir"]'
    assert shown["flow.insert_steps"] == '["lec@cts"]'
    assert shown["flow.lec_engine"] == "kepler_formal"
    assert shown["flow.max_parallel_steps"] == "4"

    # Explicit empty list clears skip_steps to run every step.
    assert (
        cli_main.run(
            ["project", "set", "flow.skip_steps", "[]", "--project", project_dir, "--plain"]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main.run(["project", "show", "flow.skip_steps", "--project", project_dir, "--plain"])
        == 0
    )
    assert _records(capsys, plain_records)[0]["value"] == "[]"


def test_project_set_writes_ecc_toml_once_and_validates_flow_and_pdk_fields(
    capsys, create_cli_project, monkeypatch, plain_records
):
    from chipcompiler.cli.command_handlers import project_config

    project_dir = create_cli_project()
    writes = []
    real_write = project_config.write_text_atomic

    def spy_write(path, content):
        writes.append(path)
        return real_write(path, content)

    monkeypatch.setattr(project_config, "write_text_atomic", spy_write)

    assert (
        cli_main.run(
            ["project", "set", "design.top", "gcd_v2", "--project", project_dir, "--plain"]
        )
        == 0
    )
    capsys.readouterr()
    assert len(writes) == 1

    for bad_args in (
        ["project", "set", "flow.max_parallel_steps", "0"],
        ["project", "set", "flow.lec_engine", "typo"],
        ["project", "set", "flow.insert_steps", "typo"],
        ["project", "set", "flow.skip_steps", "nonexistent_step"],
        ["project", "set", "pdk.overrides.mapping_file", "/no/such/layer.map"],
    ):
        assert cli_main.run([*bad_args, "--project", project_dir, "--plain"]) == 1
        assert _records(capsys, plain_records)[0]["error"] == "invalid_project_value"


def test_project_dotted_and_inline_pdk_overrides_round_trip_and_never_corrupt_toml(
    tmp_path, capsys, monkeypatch, plain_records
):
    project_dir = _manifest_project(tmp_path, monkeypatch)
    toml_path = project_dir / "ecc.toml"
    manifest_path = project_dir / "project.json"
    capsys.readouterr()

    # Dotted-key declaration under [pdk] must round-trip across show/set/sibling/unset.
    toml_text = toml_path.read_text(encoding="utf-8")
    toml_path.write_text(
        toml_text.replace("[pdk]\n", '[pdk]\noverrides.mapping_file = "old.map"\n'),
        encoding="utf-8",
    )
    assert (
        cli_main.run(
            [
                "project",
                "show",
                "pdk.overrides.mapping_file",
                "--project",
                str(project_dir),
                "--plain",
            ]
        )
        == 0
    )
    assert _records(capsys, plain_records)[0]["value"] == "old.map"

    assert (
        cli_main.run(
            [
                "project",
                "set",
                "pdk.overrides.mapping_file",
                "new.map",
                "--project",
                str(project_dir),
                "--plain",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main.run(
            [
                "project",
                "set",
                "pdk.overrides.tech",
                "tech/custom.lef",
                "--project",
                str(project_dir),
                "--plain",
            ]
        )
        == 0
    )
    capsys.readouterr()
    parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert parsed["pdk"]["overrides"] == {
        "mapping_file": "new.map",
        "tech": "tech/custom.lef",
    }

    assert (
        cli_main.run(
            [
                "project",
                "unset",
                "pdk.overrides.mapping_file",
                "--project",
                str(project_dir),
                "--plain",
            ]
        )
        == 0
    )
    capsys.readouterr()
    parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert parsed["pdk"]["overrides"] == {"tech": "tech/custom.lef"}

    # Inline-table declaration cannot be extended in TOML: edit must fail cleanly
    # and preserve both ecc.toml and project.json byte-for-byte.
    toml_path.write_text(
        toml_text.replace("[pdk]\n", '[pdk]\noverrides = { mapping_file = "old.map" }\n'),
        encoding="utf-8",
    )
    before_toml = toml_path.read_bytes()
    before_manifest = manifest_path.read_bytes()

    assert (
        cli_main.run(
            [
                "project",
                "set",
                "pdk.overrides.mapping_file",
                "new.map",
                "--project",
                str(project_dir),
                "--plain",
            ]
        )
        == 1
    )
    assert _records(capsys, plain_records)[0]["kind"] == "error"
    assert toml_path.read_bytes() == before_toml
    assert manifest_path.read_bytes() == before_manifest

    assert (
        cli_main.run(
            [
                "project",
                "unset",
                "pdk.overrides.mapping_file",
                "--project",
                str(project_dir),
                "--plain",
            ]
        )
        == 1
    )
    assert _records(capsys, plain_records)[0]["kind"] == "error"
    assert toml_path.read_bytes() == before_toml
    assert manifest_path.read_bytes() == before_manifest


def test_project_set_pdk_override_validates_against_locked_pdk_root(
    tmp_path, capsys, monkeypatch, plain_records
):
    from contextlib import contextmanager
    from pathlib import Path

    project_dir = _manifest_project(tmp_path, monkeypatch)
    pdk_a = tmp_path / "pdk_a"
    pdk_b = tmp_path / "pdk_b"
    pdk_a.mkdir()
    pdk_b.mkdir()
    (pdk_a / "layer.map").write_text("MET1 drawing 1 0\n", encoding="utf-8")
    toml_path = project_dir / "ecc.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace('root = ""', f'root = "{pdk_a}"'),
        encoding="utf-8",
    )
    seen_roots = []

    def validate_pdk(_name, root, overrides=None):
        seen_roots.append(root)
        mapping = (overrides or {}).get("mapping_file")
        if mapping and not Path(mapping).is_file():
            return f"PDK mapping file not found: {mapping}"
        return None

    @contextmanager
    def spy_lock(_project, *, blocking=True):
        # Concurrent writer switches pdk.root to pdk_b before this edit holds the lock.
        toml_path.write_text(
            toml_path.read_text(encoding="utf-8").replace(str(pdk_a), str(pdk_b)),
            encoding="utf-8",
        )
        yield

    monkeypatch.setattr("chipcompiler.cli.project.config._validate_pdk_contents", validate_pdk)
    monkeypatch.setattr("chipcompiler.cli.project.project_application.manifest_lock", spy_lock)
    capsys.readouterr()

    rc = cli_main.run(
        [
            "project",
            "set",
            "pdk.overrides.mapping_file",
            "layer.map",
            "--project",
            str(project_dir),
            "--plain",
        ]
    )

    assert rc == 1
    assert seen_roots == [str(pdk_b)]
    assert _records(capsys, plain_records)[0]["error"] == "invalid_project_value"
    assert "mapping_file" not in toml_path.read_text(encoding="utf-8")


def test_project_add_rtl_manifest_preserves_concurrent_addition_under_lock(
    tmp_path, capsys, monkeypatch, plain_records
):
    from contextlib import contextmanager

    project_dir = _manifest_project(tmp_path, monkeypatch)
    _run_project(project_dir, "set", "design.rtl", "rtl/a.v")
    toml_path = project_dir / "ecc.toml"

    @contextmanager
    def spy_lock(_project, *, blocking=True):
        # Simulate another process adding rtl/b.v before this call takes the lock.
        toml_path.write_text(
            toml_path.read_text(encoding="utf-8").replace('["rtl/a.v"]', '["rtl/a.v", "rtl/b.v"]'),
            encoding="utf-8",
        )
        yield
        # Simulate a second writer changing ecc.toml right after the lock is released:
        # the command must still report its own committed list from inside the lock.
        toml_path.write_text(
            toml_path.read_text(encoding="utf-8").replace(
                '["rtl/a.v", "rtl/b.v", "rtl/c.v"]', '["rtl/other.v"]'
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr("chipcompiler.cli.project.project_application.manifest_lock", spy_lock)
    capsys.readouterr()

    rc = cli_main.run(
        ["project", "add", "design.rtl", "rtl/c.v", "--project", str(project_dir), "--plain"]
    )

    assert rc == 0
    assert _records(capsys, plain_records)[0]["value"] == '["rtl/a.v", "rtl/b.v", "rtl/c.v"]'
    assert _manifest(project_dir)["base_design"]["rtl_list"] == [
        "rtl/a.v",
        "rtl/b.v",
        "rtl/c.v",
    ]


@pytest.mark.parametrize("with_manifest", [False, True])
def test_project_set_and_unset_preserve_crlf_line_endings(
    tmp_path, capsys, monkeypatch, with_manifest
):
    if with_manifest:
        project_dir = _manifest_project(tmp_path, monkeypatch)
    else:
        project_dir = tmp_path / "plain_proj"
        project_dir.mkdir()
    toml_path = project_dir / "ecc.toml"
    toml_path.write_bytes(
        b'[design]\r\nname = "gcd"\r\ntop = "gcd"\r\nrtl = ["rtl/gcd.v"]\r\n'
        b'\r\n[pdk]\r\nname = "ics55"\r\nroot = ""\r\n'
    )
    capsys.readouterr()

    assert (
        cli_main.run(["project", "set", "design.clock_port", "clk", "--project", str(project_dir)])
        == 0
    )
    capsys.readouterr()
    after_set = toml_path.read_bytes()
    assert b'clock_port = "clk"\r\n' in after_set
    assert b"\n" not in after_set.replace(b"\r\n", b"")

    assert (
        cli_main.run(["project", "unset", "design.clock_port", "--project", str(project_dir)]) == 0
    )
    capsys.readouterr()
    after_unset = toml_path.read_bytes()
    assert b"clock_port" not in after_unset
    assert b"\n" not in after_unset.replace(b"\r\n", b"")
