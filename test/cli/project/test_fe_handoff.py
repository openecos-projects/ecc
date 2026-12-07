import hashlib
import json
import tomllib
from pathlib import Path

import pytest

from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver, load_project_config
from chipcompiler.cli.project.fe_handoff import import_fe_handoff
from chipcompiler.cli.project.rtl_import import RtlImportError, import_project_rtl
from chipcompiler.cli.project.timing_template import SDC_INPUT_FILENAME, SDC_INPUT_TEMPLATE

_TOML = '[design]\nname = "demo"\ntop = "demo"\nrtl = []\n'


def _project(root: Path, toml: str = _TOML) -> Path:
    root.mkdir(parents=True)
    (root / "ecc.toml").write_text(toml, encoding="utf-8")
    (root / "project.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "demo",
                "design_name": "demo",
                "root_path": str(root.resolve()),
                "base_design": {},
                "workspaces": [],
            }
        ),
        encoding="utf-8",
    )
    return root


def _entry(path: Path, listed: str) -> dict:
    return {"path": listed, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _handoff(directory: Path, tree: Path, *, bundled: bool = False, **changes) -> Path:
    """A version 1 manifest for the design below *tree*, as ``ecc-fe handoff`` writes it."""

    def listed(path: Path) -> str:
        return str(path.relative_to(directory)) if bundled else str(path)

    document = {
        "schema_version": 1,
        "kind": "ecc-fe-handoff",
        "generator": {"name": "ecc-fe", "version": "0.1.0"},
        "source": {"project": "/fe/project", "run": "default", "workspace": "/fe/run"},
        "design": {
            "name": "core",
            "kind": "rtl",
            "top": "core",
            "clock_port": "clock",
            "frequency_mhz": 50.0,
            "parameters": ["WIDTH=8"],
            "sdc": None,
        },
        "rtl": {
            "bundled": bundled,
            "root": "rtl" if bundled else None,
            "files": [
                _entry(tree / "a/util.sv", listed(tree / "a/util.sv")),
                _entry(tree / "b/util.sv", listed(tree / "b/util.sv")),
            ],
            "headers": [_entry(tree / "inc/bus/defs.svh", listed(tree / "inc/bus/defs.svh"))],
            "incdirs": [listed(tree / "a"), listed(tree / "b"), listed(tree / "inc")],
            "libdirs": [],
            "libexts": [],
            "defines": ["FAST", "DEPTH=4"],
            "filelist": "design.f",
        },
        "flow": {"status": "complete", "state": "success", "blockers": []},
    }
    for dotted, value in changes.items():
        table, _, name = dotted.partition("__")
        if name:
            document[table][name] = value
        else:
            document[table] = value
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "handoff.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _design(root: Path) -> Path:
    for name, text in {
        "a/util.sv": '`include "bus/defs.svh"\nmodule core; endmodule\n',
        "b/util.sv": "module util; endmodule\n",
        "inc/bus/defs.svh": "`define BUS 1\n",
        "a/unrelated.txt": "not part of the design\n",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def _files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


_FILELIST = (
    "# Imported from an ECC-FE handoff (ecc-fe 0.1.0, run default).\n"
    "+incdir+a\n"
    "+incdir+b\n"
    "+incdir+inc\n"
    "+define+FAST\n"
    "+define+DEPTH=4\n"
    "-G WIDTH=8\n"
    "a/util.sv\n"
    "b/util.sv\n"
)


def test_import_copies_what_the_manifest_lists_and_declares_it(tmp_path):
    project = _project(tmp_path / "project")
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"))

    records = import_fe_handoff(str(project), str(manifest))

    # Equally named sources keep their directories; a file the manifest does not list stays.
    assert _files(project / "rtl") == ["a/util.sv", "b/util.sv", "design.f", "inc/bus/defs.svh"]
    assert (project / "rtl/design.f").read_text() == _FILELIST
    assert records == [
        {
            "project": str(project),
            "status": "rtl_imported",
            "filelist": "rtl/design.f",
            "rtl": ["rtl/a/util.sv", "rtl/b/util.sv"],
            "include_dirs": ["rtl/a", "rtl/b", "rtl/inc"],
            "top": "core",
            "clock_port": "clock",
            "frequency_mhz": 50.0,
            "sdc": None,
            "handoff": str(manifest),
            "frontend": "ecc-fe 0.1.0",
        }
    ]
    toml = (project / "ecc.toml").read_text()
    assert 'rtl = ["rtl/design.f"]' in toml
    assert 'top = "core"' in toml
    assert 'clock_port = "clock"' in toml
    assert "frequency_mhz = 50.0" in toml
    assert json.loads((project / "project.json").read_text())["base_design"] == {
        "rtl_list": ["rtl/a/util.sv", "rtl/b/util.sv"],
        "top_module": "core",
        "clock": "clock",
        "frequency_mhz": 50.0,
        "origin_verilog": "rtl/a/util.sv",
        "origin_filelist": "rtl/design.f",
    }


def test_import_reads_a_bundle_by_its_directory(tmp_path):
    project = _project(tmp_path / "project")
    bundle = tmp_path / "export"
    _handoff(bundle, _design(bundle / "rtl"), bundled=True)

    import_fe_handoff(str(project), str(bundle))

    assert (project / "rtl/design.f").read_text() == _FILELIST


def test_import_keeps_an_include_directory_above_the_sources(tmp_path):
    project = _project(tmp_path / "project")
    design = _design(tmp_path / "design")
    manifest = _handoff(
        tmp_path / "handoff",
        design,
        rtl__files=[_entry(design / "a/util.sv", str(design / "a/util.sv"))],
        rtl__headers=[],
        rtl__incdirs=[str(design), str(tmp_path / "elsewhere")],
        rtl__defines=[],
        design__parameters=[],
    )

    import_fe_handoff(str(project), str(manifest))

    # `include "a/..."` through the directory above still resolves; a
    # directory that holds nothing of the design is not carried over.
    assert (project / "rtl/design.f").read_text() == (
        "# Imported from an ECC-FE handoff (ecc-fe 0.1.0, run default).\n+incdir+.\na/util.sv\n"
    )


def test_import_without_a_known_clock_leaves_the_clock_port(tmp_path):
    project = _project(tmp_path / "project")
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"), design__clock_port=None)

    import_fe_handoff(str(project), str(manifest))

    assert "clock_port" not in (project / "ecc.toml").read_text()


@pytest.mark.parametrize(
    ("frequency", "clock", "runs_at"),
    [
        (50.0, "create_clock -name CLK_clock -period 20 [get_ports clock]", 50.0),
        (150.0, "create_clock -name CLK_clock -period 6.666666667 [get_ports clock]", 150.0),
        # A manifest without a frequency keeps the template's period.
        (None, "create_clock -name CLK_clock -period 10 [get_ports clock]", 100.0),
    ],
)
def test_import_points_an_unedited_timing_template_at_the_design(
    tmp_path, frequency, clock, runs_at
):
    project = _project(tmp_path / "project", _TOML + f'sdc = "{SDC_INPUT_FILENAME}"\n')
    (project / SDC_INPUT_FILENAME).write_text(SDC_INPUT_TEMPLATE, encoding="utf-8")
    manifest = _handoff(
        tmp_path / "handoff", _design(tmp_path / "design"), design__frequency_mhz=frequency
    )

    (result,) = import_fe_handoff(str(project), str(manifest))

    # The template's `clk` at 10 ns becomes the clock the frontend handed off.
    timing = (project / SDC_INPUT_FILENAME).read_text(encoding="utf-8")
    assert clock in timing.splitlines()
    assert "CLK_clk" not in timing
    assert "[get_ports clk]" not in timing
    # ECC reads the project's clock from that file, and the record says so.
    cfg = load_project_config(str(project / "ecc.toml"))
    assert cfg.design_clock_port == "clock"
    assert cfg.design_frequency_mhz == pytest.approx(runs_at)
    assert result["frequency_mhz"] == pytest.approx(runs_at)


def test_import_warns_when_an_edited_timing_input_differs_from_the_design(tmp_path):
    edited = SDC_INPUT_TEMPLATE.replace("-period 10", "-period 8")
    project = _project(tmp_path / "project", _TOML + f'sdc = "{SDC_INPUT_FILENAME}"\n')
    (project / SDC_INPUT_FILENAME).write_text(edited, encoding="utf-8")
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"))

    port, frequency, result = import_fe_handoff(str(project), str(manifest))

    assert port == {
        "kind": "warning",
        "warning": "clock_port_mismatch",
        "clock_port": "clock",
        "constrained_port": "clk",
        "timing_input": SDC_INPUT_FILENAME,
        "reason": "the timing input declares the primary clock on another port "
        "than the clock of the imported design; edit its primary_clocks",
    }
    assert frequency == {
        "kind": "warning",
        "warning": "fe_handoff_frequency_mismatch",
        "frequency_mhz": 50.0,
        "constrained_frequency_mhz": 125.0,
        "timing_input": SDC_INPUT_FILENAME,
        "reason": "the timing input declares the primary clock at another frequency "
        "than the frontend ran the design at; edit -period in its primary_clocks",
    }
    # The file is the user's: it is kept, and the record gives what the project runs at.
    assert (project / SDC_INPUT_FILENAME).read_text(encoding="utf-8") == edited
    assert result["frequency_mhz"] == 125.0


def _template_project(root: Path, timing: str = SDC_INPUT_TEMPLATE) -> Path:
    """A project with the timing template and no PDK binding."""
    project = _project(root, _TOML + f'sdc = "{SDC_INPUT_FILENAME}"\n')
    (project / SDC_INPUT_FILENAME).write_text(timing, encoding="utf-8")
    return project


def test_import_sets_up_a_design_the_frontend_found_without_a_clock(tmp_path):
    project = _template_project(tmp_path / "project")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source="none",
    )

    (result,) = import_fe_handoff(str(project), str(manifest))

    # The unedited template's `clk` goes; the frontend's frequency is the budget.
    assert result["no_clock"] is True
    config = tomllib.loads((project / "ecc.toml").read_text())
    assert config["design"] == {
        "name": "demo",
        "top": "core",
        "rtl": ["rtl/design.f"],
        "frequency_mhz": 50.0,
    }
    assert config["flow"] == {"no_clock": True}


@pytest.mark.parametrize("rtl_only_import", [False, True], ids=["direct", "after-rtl-import"])
def test_reimport_switches_clock_mode_in_both_directions(tmp_path, rtl_only_import):
    project = _template_project(tmp_path / "project")
    source = _design(tmp_path / "design")
    clocked = _handoff(tmp_path / "clocked", source, design__frequency_mhz=200)
    clockless = _handoff(
        tmp_path / "clockless",
        source,
        design__clock_port=None,
        design__clock_port_source="none",
    )
    import_fe_handoff(str(project), str(clocked))

    (result,) = import_fe_handoff(str(project), str(clockless), force=True)

    cfg = load_project_config(str(project / "ecc.toml"))
    assert (cfg.design_clock_port, cfg.design_sdc) == ("", "")
    assert ProjectNoClockDecisionResolver(cfg).resolve().enabled
    base = json.loads((project / "project.json").read_text())["base_design"]
    assert "clock" not in base and "sdc" not in base
    assert result["no_clock"] is True

    if rtl_only_import:
        import_project_rtl(str(project), verilog=(str(source / "b/util.sv"),))

    (result,) = import_fe_handoff(str(project), str(clocked), force=True)

    cfg = load_project_config(str(project / "ecc.toml"))
    assert (cfg.design_clock_port, cfg.design_frequency_mhz) == ("clock", 200)
    assert not ProjectNoClockDecisionResolver(cfg).resolve().enabled
    assert "no_clock" not in result


@pytest.mark.parametrize("edit_template", [False, True], ids=["managed", "edited"])
@pytest.mark.parametrize("path_form", ["default", "dot-relative", "absolute"])
def test_reimport_updates_only_the_unchanged_generated_template(tmp_path, edit_template, path_form):
    project = _template_project(tmp_path / "project")
    template = project / SDC_INPUT_FILENAME
    timing_reference = {
        "default": template.name,
        "dot-relative": f"./{template.name}",
        "absolute": str(template),
    }[path_form]
    config = project / "ecc.toml"
    config.write_text(
        config.read_text().replace(json.dumps(template.name), json.dumps(timing_reference)),
        encoding="utf-8",
    )
    source = _design(tmp_path / "design")
    earlier = _handoff(tmp_path / "earlier", source, design__frequency_mhz=200)
    later = _handoff(tmp_path / "later", source, design__frequency_mhz=100)
    import_fe_handoff(str(project), str(earlier))
    if edit_template:
        template.write_text(template.read_text().replace("-period 5", "-period 8"))
    previous = template.read_text()

    *warnings, result = import_fe_handoff(str(project), str(later), force=True)

    cfg = load_project_config(str(project / "ecc.toml"))
    if edit_template:
        assert [record["warning"] for record in warnings] == ["fe_handoff_frequency_mismatch"]
        assert result["frequency_mhz"] == cfg.design_frequency_mhz == 125
        assert template.read_text() == previous
    else:
        assert warnings == []
        assert result["frequency_mhz"] == cfg.design_frequency_mhz == 100
        assert "create_clock -name CLK_clock -period 10 [get_ports clock]" in template.read_text()


def test_reimport_warns_before_retaining_a_no_clock_setting_with_no_owner(tmp_path):
    project = _project(tmp_path / "project", _TOML + "\n[flow]\nno_clock = true\n")
    clocked = _handoff(tmp_path / "handoff", _design(tmp_path / "design"))

    warning, result = import_fe_handoff(str(project), str(clocked), force=True)

    cfg = load_project_config(str(project / "ecc.toml"))
    assert ProjectNoClockDecisionResolver(cfg).resolve().enabled
    assert warning["warning"] == "fe_handoff_clock_mode_mismatch"
    assert result["clock_port"] == "clock"


def test_import_keeps_an_edited_timing_input_of_a_design_without_a_clock(tmp_path):
    project = _template_project(
        tmp_path / "project", SDC_INPUT_TEMPLATE.replace("-period 10", "-period 5")
    )
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source="none",
    )

    warning, result = import_fe_handoff(str(project), str(manifest))

    assert warning == {
        "kind": "warning",
        "warning": "fe_handoff_clockless_timing_input",
        "timing_input": SDC_INPUT_FILENAME,
        "constrained_port": "clk",
        "reason": "the frontend found no clock in the design, but the timing input "
        "declares one; to run without a clock, unset design.sdc",
    }
    assert "no_clock" not in result
    assert "no_clock" not in (project / "ecc.toml").read_text()


def test_clockless_import_preserves_a_timing_input_declared_in_project_json(tmp_path):
    project = _project(tmp_path / "project")
    timing = project / "custom.toml"
    text = SDC_INPUT_TEMPLATE.replace("-period 10", "-period 8")
    timing.write_text(text, encoding="utf-8")
    project_json = project / "project.json"
    document = json.loads(project_json.read_text())
    document["base_design"]["sdc"] = timing.name
    project_json.write_text(json.dumps(document), encoding="utf-8")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source="none",
    )

    warning, result = import_fe_handoff(str(project), str(manifest))

    assert warning["warning"] == "fe_handoff_clockless_timing_input"
    assert result["frequency_mhz"] == 125
    assert "no_clock" not in result
    assert json.loads(project_json.read_text())["base_design"]["sdc"] == timing.name
    assert timing.read_text() == text


def test_import_warns_when_the_frontend_could_not_tell_the_clock(tmp_path):
    project = _template_project(tmp_path / "project")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source=None,
    )

    warning, _result = import_fe_handoff(str(project), str(manifest))

    assert warning == {
        "kind": "warning",
        "warning": "fe_handoff_clock_unknown",
        "constrained_port": "clk",
        "timing_input": SDC_INPUT_FILENAME,
        "reason": "the frontend could not tell the clock of the design; check that the "
        "timing input's clock is a port of the top module, or, for a design "
        "without a clock, set flow.no_clock = true and unset design.sdc",
    }


def _template_project(root: Path, timing: str = SDC_INPUT_TEMPLATE) -> Path:
    """A project as ``ecc init`` leaves it, before ``ecc pdk set-root``: the timing
    template, and a project.json complete enough for ``ecc project set``."""
    project = _project(root, _TOML + f'sdc = "{SDC_INPUT_FILENAME}"\n')
    (project / SDC_INPUT_FILENAME).write_text(timing, encoding="utf-8")
    manifest = json.loads((project / "project.json").read_text(encoding="utf-8"))
    manifest["root_path"] = str(project.resolve())
    (project / "project.json").write_text(json.dumps(manifest), encoding="utf-8")
    return project


def test_import_sets_up_a_design_the_frontend_found_without_a_clock(tmp_path):
    project = _template_project(tmp_path / "project")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source="none",
    )

    (result,) = import_fe_handoff(str(project), str(manifest))

    # The unedited template's `clk` goes; the frontend's frequency is the budget.
    assert result["no_clock"] is True
    config = tomllib.loads((project / "ecc.toml").read_text())
    assert config["design"] == {
        "name": "demo",
        "top": "core",
        "rtl": ["rtl/design.f"],
        "frequency_mhz": 50.0,
    }
    assert config["flow"] == {"no_clock": True}


def test_import_keeps_an_edited_timing_input_of_a_design_without_a_clock(tmp_path):
    project = _template_project(
        tmp_path / "project", SDC_INPUT_TEMPLATE.replace("-period 10", "-period 5")
    )
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source="none",
    )

    warning, result = import_fe_handoff(str(project), str(manifest))

    assert warning == {
        "kind": "warning",
        "warning": "fe_handoff_clockless_timing_input",
        "timing_input": SDC_INPUT_FILENAME,
        "constrained_port": "clk",
        "reason": "the frontend found no clock in the design, but the timing input "
        "declares one; to run without a clock, unset design.sdc",
    }
    assert "no_clock" not in result
    assert "no_clock" not in (project / "ecc.toml").read_text()


def test_import_warns_when_the_frontend_could_not_tell_the_clock(tmp_path):
    project = _template_project(tmp_path / "project")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        design__clock_port=None,
        design__clock_port_source=None,
    )

    warning, _result = import_fe_handoff(str(project), str(manifest))

    assert warning == {
        "kind": "warning",
        "warning": "fe_handoff_clock_unknown",
        "constrained_port": "clk",
        "timing_input": SDC_INPUT_FILENAME,
        "reason": "the frontend could not tell the clock of the design; check that the "
        "timing input's clock is a port of the top module, or, for a design "
        "without a clock, set flow.no_clock = true and unset design.sdc",
    }


def _constraints(directory: Path, text: str) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "core.sdc"
    path.write_text(text, encoding="utf-8")
    return {"sdc": _entry(path, str(path))}


def test_import_takes_the_timing_input_the_manifest_names(tmp_path):
    project = _project(tmp_path / "project", _TOML + f'sdc = "{SDC_INPUT_FILENAME}"\n')
    (project / SDC_INPUT_FILENAME).write_text(SDC_INPUT_TEMPLATE, encoding="utf-8")
    timing = SDC_INPUT_TEMPLATE.replace("[get_ports clk]", "[get_ports clock]")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        constraints=_constraints(tmp_path / "fe", timing),
    )

    records = import_fe_handoff(str(project), str(manifest))

    # The timing input now constrains the clock of the design: no warning.
    assert [record.get("sdc") for record in records] == ["constraints/core.sdc"]
    assert (project / "constraints/core.sdc").read_text() == timing
    assert 'sdc = "constraints/core.sdc"' in (project / "ecc.toml").read_text()
    base_design = json.loads((project / "project.json").read_text())["base_design"]
    assert base_design["sdc"] == "constraints/core.sdc"
    # A second import replaces it only when told to.
    with pytest.raises(RtlImportError) as raised:
        import_fe_handoff(str(project), str(manifest))
    assert raised.value.code == "rtl_target_exists"
    import_fe_handoff(str(project), str(manifest), force=True)


@pytest.mark.parametrize("link_directory", [True, False], ids=["directory", "file"])
def test_import_refuses_timing_destinations_outside_the_project(tmp_path, link_directory):
    project = _project(tmp_path / "project")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        constraints=_constraints(tmp_path / "fe", SDC_INPUT_TEMPLATE),
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    timing = outside / "core.sdc"
    timing.write_text("keep this file\n")
    if link_directory:
        (project / "constraints").symlink_to(outside, target_is_directory=True)
    else:
        (project / "constraints").mkdir()
        (project / "constraints/core.sdc").symlink_to(timing)
    original_config = (project / "ecc.toml").read_bytes()
    original_manifest = (project / "project.json").read_bytes()

    with pytest.raises(RtlImportError) as raised:
        import_fe_handoff(str(project), str(manifest), force=True)

    assert raised.value.code == "rtl_path_escape"
    assert timing.read_text() == "keep this file\n"
    assert _files(project / "rtl") == []
    assert (project / "ecc.toml").read_bytes() == original_config
    assert (project / "project.json").read_bytes() == original_manifest


def test_import_leaves_out_constraints_that_are_an_sdc_script(tmp_path):
    project = _project(tmp_path / "project", _TOML + f'sdc = "{SDC_INPUT_FILENAME}"\n')
    (project / SDC_INPUT_FILENAME).write_text(SDC_INPUT_TEMPLATE, encoding="utf-8")
    script = "create_clock -name CLK -period 10 [get_ports clock]\n"
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        constraints=_constraints(tmp_path / "fe", script),
    )

    warning, result = import_fe_handoff(str(project), str(manifest))

    assert warning["warning"] == "fe_handoff_sdc_not_imported"
    assert warning["path"] == str(tmp_path / "fe/core.sdc")
    assert "not a full SDC/Tcl script" in warning["reason"]
    assert warning["reason"].endswith("The project's design.sdc is unchanged.")
    # The design is imported all the same, and the project keeps its timing input.
    assert result["status"] == "rtl_imported"
    assert result["sdc"] is None
    assert not (project / "constraints").exists()
    assert f'sdc = "{SDC_INPUT_FILENAME}"' in (project / "ecc.toml").read_text()
    # That input, still the template, takes the clock of the design.
    assert "[get_ports clock]" in (project / SDC_INPUT_FILENAME).read_text()


def test_import_refuses_constraints_that_changed_after_the_handoff(tmp_path):
    project = _project(tmp_path / "project")
    constraints = _constraints(tmp_path / "fe", SDC_INPUT_TEMPLATE)
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"), constraints=constraints)
    (tmp_path / "fe/core.sdc").write_text("edited\n", encoding="utf-8")

    with pytest.raises(RtlImportError) as raised:
        import_fe_handoff(str(project), str(manifest))

    assert raised.value.code == "fe_handoff_file_changed"
    assert not (project / "rtl").exists()


def _changed(design: Path) -> None:
    (design / "b/util.sv").write_text("module util; wire late_edit; endmodule\n")


def _removed(design: Path) -> None:
    (design / "inc/bus/defs.svh").unlink()


@pytest.mark.parametrize(
    ("changes", "after", "code"),
    [
        ({"kind": "something-else"}, None, "fe_handoff_invalid"),
        ({"schema_version": 2}, None, "fe_handoff_unsupported_version"),
        (
            {"flow": {"status": "incomplete", "blockers": [{"step": "lint", "reason": "failed"}]}},
            None,
            "fe_handoff_incomplete",
        ),
        ({"rtl__libdirs": ["/lib/cells"]}, None, "fe_handoff_unsupported"),
        ({"design": {"name": "core"}}, None, "fe_handoff_invalid"),
        ({"rtl__files": []}, None, "fe_handoff_invalid"),
        ({}, _changed, "fe_handoff_file_changed"),
        ({}, _removed, "fe_handoff_file_missing"),
    ],
)
def test_import_refuses_a_manifest_it_cannot_honour(tmp_path, changes, after, code):
    project = _project(tmp_path / "project")
    design = _design(tmp_path / "design")
    manifest = _handoff(tmp_path / "handoff", design, **changes)
    if after:
        after(design)

    with pytest.raises(RtlImportError) as error:
        import_fe_handoff(str(project), str(manifest))

    assert error.value.code == code
    # Refused before anything is written.
    assert _files(project) == ["ecc.toml", "project.json"]
    assert (project / "ecc.toml").read_text() == _TOML


def test_import_reports_a_manifest_that_is_not_there(tmp_path):
    project = _project(tmp_path / "project")

    with pytest.raises(RtlImportError) as error:
        import_fe_handoff(str(project), str(tmp_path / "nowhere"))

    assert error.value.code == "fe_handoff_not_found"


def test_import_replaces_an_earlier_import_only_with_force(tmp_path):
    project = _project(tmp_path / "project")
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"))
    import_fe_handoff(str(project), str(manifest))

    with pytest.raises(RtlImportError) as error:
        import_fe_handoff(str(project), str(manifest))
    assert error.value.code == "rtl_target_exists"

    import_fe_handoff(str(project), str(manifest), force=True)
    assert (project / "rtl/design.f").read_text() == _FILELIST


def test_import_rejects_empty_incdir_colliding_with_generated_filelist(tmp_path):
    project = _project(tmp_path / "project")
    design = _design(tmp_path / "design")
    colliding_incdir = design / "design.f"
    colliding_incdir.mkdir()
    manifest = _handoff(
        tmp_path / "handoff",
        design,
        rtl__incdirs=[str(colliding_incdir)],
    )
    before_toml = (project / "ecc.toml").read_bytes()
    before_manifest = (project / "project.json").read_bytes()

    with pytest.raises(RtlImportError) as error:
        import_fe_handoff(str(project), str(manifest))

    assert error.value.code == "rtl_target_collision"
    assert not (project / "rtl").exists()
    assert (project / "ecc.toml").read_bytes() == before_toml
    assert (project / "project.json").read_bytes() == before_manifest


@pytest.mark.parametrize("target_name", [".manifest.lock", "ecc.toml", "project.json"])
def test_import_refuses_timing_target_aliasing_project_metadata_or_lock(tmp_path, target_name):
    project = _project(tmp_path / "project")
    protected = project / target_name
    if not protected.exists():
        protected.write_text("lock-sentinel\n", encoding="utf-8")
    before_inode = protected.stat().st_ino
    before_protected = protected.read_bytes()
    before_toml = (project / "ecc.toml").read_bytes()
    before_manifest = (project / "project.json").read_bytes()

    (project / "constraints").mkdir()
    (project / "constraints" / "core.sdc").symlink_to(protected)
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        constraints=_constraints(tmp_path / "fe", SDC_INPUT_TEMPLATE),
    )

    with pytest.raises(RtlImportError) as error:
        import_fe_handoff(str(project), str(manifest), force=True)

    assert error.value.code == "rtl_path_escape"
    assert protected.stat().st_ino == before_inode
    assert protected.read_bytes() == before_protected
    assert not (project / "rtl").exists()
    assert (project / "ecc.toml").read_bytes() == before_toml
    assert (project / "project.json").read_bytes() == before_manifest


def test_import_force_preserves_existing_private_filelist_mode(tmp_path):
    import stat

    project = _project(tmp_path / "project")
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"))
    import_fe_handoff(str(project), str(manifest))
    filelist = project / "rtl" / "design.f"
    filelist.chmod(0o600)

    import_fe_handoff(str(project), str(manifest), force=True)

    assert stat.S_IMODE(filelist.stat().st_mode) == 0o600
    assert filelist.read_text(encoding="utf-8") == _FILELIST


def test_import_fe_handoff_stays_pinned_if_project_renamed_during_staging(tmp_path, monkeypatch):
    import chipcompiler.cli.project.fe_handoff as fe_handoff_module

    project = _project(tmp_path / "project")
    moved = tmp_path / "moved_project"
    matching_sdc = SDC_INPUT_TEMPLATE.replace("[get_ports clk]", "[get_ports clock]")
    manifest = _handoff(
        tmp_path / "handoff",
        _design(tmp_path / "design"),
        constraints=_constraints(tmp_path / "fe", matching_sdc),
    )

    real_copy2 = fe_handoff_module.shutil.copy2
    swapped = False

    def rename_project_during_staging(src, dst, *args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            project.rename(moved)
            decoy = _project(project)
            (decoy / "rtl" / "other").mkdir(parents=True)
            (decoy / "rtl" / "a").symlink_to(decoy / "rtl" / "other", target_is_directory=True)
            (decoy / "constraints").mkdir()
            (decoy / "constraints" / "core.sdc").write_text(
                SDC_INPUT_TEMPLATE.replace("[get_ports clk]", "[get_ports decoy_clk]"),
                encoding="utf-8",
            )
            (decoy / "ecc.toml").write_text(
                '[design]\nname = "decoy"\ntop = "decoy"\nrtl = []\nsdc = "constraints/core.sdc"\n',
                encoding="utf-8",
            )
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(fe_handoff_module.shutil, "copy2", rename_project_during_staging)
    records = import_fe_handoff(str(project), str(manifest))

    assert records[-1]["status"] == "rtl_imported"
    # _clock_warnings must read constraints/core.sdc from the pinned moved project, not the decoy.
    assert not any(rec.get("warning") == "clock_port_mismatch" for rec in records)
    assert (moved / "rtl" / "design.f").is_file()
    assert (moved / "rtl" / "a" / "util.sv").is_file()
    assert not (moved / "rtl" / "other").exists()
    assert 'rtl = ["rtl/design.f"]' in (moved / "ecc.toml").read_text(encoding="utf-8")
    moved_manifest = json.loads((moved / "project.json").read_text(encoding="utf-8"))
    assert moved_manifest["base_design"]["origin_filelist"] == "rtl/design.f"
    # Decoy placed at the original path must remain completely untouched.
    assert not (project / "rtl" / "design.f").exists()
    assert list((project / "rtl" / "other").iterdir()) == []
    assert 'name = "decoy"' in (project / "ecc.toml").read_text(encoding="utf-8")


def test_import_fe_handoff_publishes_verified_snapshot_despite_concurrent_rebuild(
    tmp_path, monkeypatch
):
    import chipcompiler.cli.project.fe_handoff as fe_handoff_module

    project = _project(tmp_path / "project")
    design = _design(tmp_path / "design")
    sdc_file = _constraints(tmp_path / "fe", SDC_INPUT_TEMPLATE)
    manifest = _handoff(tmp_path / "handoff", design, constraints=sdc_file)
    original_a = (design / "a" / "util.sv").read_text(encoding="utf-8")

    real_stage = fe_handoff_module._stage_verified

    def mutate_sources_after_stage(base, entries, stage_root, counter):
        pairs = real_stage(base, entries, stage_root, counter)
        for origin_path, _staged in pairs:
            origin_path.write_text("module tampered_after_verify; endmodule\n", encoding="utf-8")
        return pairs

    monkeypatch.setattr(fe_handoff_module, "_stage_verified", mutate_sources_after_stage)
    records = import_fe_handoff(str(project), str(manifest))

    assert records[-1]["status"] == "rtl_imported"
    assert (project / "rtl" / "a" / "util.sv").read_text(encoding="utf-8") == original_a
    assert (project / "constraints" / "core.sdc").read_text(encoding="utf-8") == SDC_INPUT_TEMPLATE


def test_import_fe_handoff_formats_special_chars_for_filelist_roundtrip(tmp_path):
    from chipcompiler.utility.filelist import parse_filelist, parse_incdir_directives

    project = _project(tmp_path / "project")
    design = tmp_path / "special_design"
    inc_dir = design / "a+b"
    inc_dir.mkdir(parents=True)
    header = inc_dir / "defs.svh"
    header.write_text("`define SPECIAL 1\n", encoding="utf-8")
    source = design / "top#1.v"
    source.write_text('`include "defs.svh"\nmodule top; endmodule\n', encoding="utf-8")

    manifest_path = tmp_path / "handoff_special" / "handoff.json"
    manifest_path.parent.mkdir(parents=True)
    document = {
        "schema_version": 1,
        "kind": "ecc-fe-handoff",
        "generator": {"name": "ecc-fe", "version": "0.1.0"},
        "source": {"run": "run-special"},
        "design": {"top": "top", "clock_port": "clk", "parameters": []},
        "rtl": {
            "files": [_entry(source, str(source))],
            "headers": [_entry(header, str(header))],
            "incdirs": [str(inc_dir)],
            "defines": [],
            "libdirs": [],
        },
        "flow": {"status": "complete", "blockers": []},
    }
    manifest_path.write_text(json.dumps(document), encoding="utf-8")

    records = import_fe_handoff(str(project), str(manifest_path))
    assert records[-1]["status"] == "rtl_imported"
    generated_fl = project / "rtl" / "design.f"
    assert parse_filelist(str(generated_fl)) == ["top#1.v"]
    assert parse_incdir_directives(str(generated_fl)) == ["a+b"]
    assert (project / "rtl" / "top#1.v").is_file()
    assert (project / "rtl" / "a+b" / "defs.svh").is_file()


def test_import_fe_handoff_follows_valid_internal_rtl_directory_alias(tmp_path):
    project = _project(tmp_path / "project")
    (project / "rtl" / "real_a").mkdir(parents=True)
    (project / "rtl" / "a").symlink_to("real_a", target_is_directory=True)
    manifest = _handoff(tmp_path / "handoff", _design(tmp_path / "design"))

    records = import_fe_handoff(str(project), str(manifest))
    assert records[-1]["status"] == "rtl_imported"
    assert (project / "rtl" / "real_a" / "util.sv").is_file()
