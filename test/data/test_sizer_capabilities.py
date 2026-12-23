"""Pin and check the full ECC command to native hold-pass path without running EDA."""

import json
import sys
import tomllib

import pytest

from chipcompiler.data.config_params import sizer_native
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.types import SkippableStepEnum
from chipcompiler.data.workspace.models import OriginDesign, Workspace
from chipcompiler.tools.ecc_sizer import builder
from scripts import parameter_capabilities as generator

_SOURCE = """
void Sizer::readCmdFile(const char* file) {
    if(opt.key == "-hold_only") holdOnlyMode = true;
    else if(opt.key == "-hold_margin" && opt.has_value) {
        const double margin = ecc::parseOptionDouble(opt);
        if(margin < 0.0) { exit(1); }
        hold_margin = margin;
    }
    else if(opt.key == "-use_gr_rc" && opt.has_value) {
        const int rc = ecc::parseOptionInt(opt);
        if(rc != 0 && rc != 1) { exit(1); }
        use_gr_rc = rc == 1;
    }
    else if(opt.key == "-unused") unused = true;
}
void Sizer::ReportOptions() {
    cout << "Hold margin : " << hold_margin << " ns";
}
void Sizer::runHoldOnly() {
    design->evalTclString("repair_timing -hold -hold_margin " + to_string(hold_margin));
    refreshOpenStaParasitics(true);
}
void Sizer::refreshOpenStaParasitics(bool verbose) {
    if(!use_gr_rc || (!noSPEF && !spefFile.empty())) {
        design->evalTclString("estimate_parasitics -placement");
        return;
    }
    design->evalTclString("estimate_parasitics -global_routing");
}
int main(int argc, char **argv) {
    _sizer.readCmdFile(CMD_FI);
    _sizer.ReportOptions();
    if(_sizer.holdOnlyMode) { _sizer.runHoldOnly(); return 0; }
}
"""


def test_sizer_contract_generated_from_pinned_object_only(tmp_path, monkeypatch):
    with generator.REVISIONS.open("rb") as stream:
        pin = tomllib.load(stream)["sizer"]["git_commit"]
    assert generator.sizer_revision() == sizer_native.SOURCE_VERSION == pin, (
        "run python scripts/parameter_capabilities.py --sizer-repo <path>"
    )
    expected = generator.SIZER_OUTPUT.read_text(encoding="utf-8")

    def git(*args):
        assert args == (
            "--no-replace-objects",
            "-C",
            str(tmp_path.resolve()),
            "show",
            f"{pin}:src/sizer.cpp",
        )
        return _SOURCE

    monkeypatch.setattr(generator, "_git", git)
    monkeypatch.setattr(generator, "SIZER_OUTPUT", tmp_path / "sizer_native.py")
    monkeypatch.setattr(generator, "OUTPUT", tmp_path / "irt.py")
    monkeypatch.setattr(sys, "argv", ["parameter_capabilities.py", "--sizer-repo", str(tmp_path)])
    generator.main()
    assert generator.SIZER_OUTPUT.read_text(encoding="utf-8") == expected
    assert not generator.OUTPUT.exists()

    # The existing no-argument generator remains independent of any Sizer checkout.
    monkeypatch.setattr(sys, "argv", ["parameter_capabilities.py"])
    monkeypatch.setattr(generator, "render", lambda: "iRT")
    monkeypatch.setattr(generator, "render_sizer", lambda _: pytest.fail("unexpected Sizer access"))
    generator.main()
    assert generator.OUTPUT.read_text(encoding="utf-8") == "iRT"
    assert generator.SIZER_OUTPUT.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("pin", ["HEAD", "f" * 10, "x" * 40])
def test_sizer_requires_full_pin(tmp_path, monkeypatch, pin):
    revision = tmp_path / "revision.toml"
    revision.write_text(f'[sizer]\ngit_commit = "{pin}"\n', encoding="utf-8")
    monkeypatch.setattr(generator, "REVISIONS", revision)
    with pytest.raises(ValueError, match="full commit"):
        generator.sizer_revision()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"-hold_margin" &&', '"-ignored" &&'),
        ('"-unused"', '"-hold_margin"'),
        ('evalTclString("repair_timing', 'log_evalTclString("repair_timing'),
        ("hold_margin = margin;", "hold_margin = 0;"),
        ("margin < 0.0", "margin < -1"),
        ("holdOnlyMode = true;", "holdOnlyMode = false;"),
        ("_sizer.readCmdFile(CMD_FI);", ""),
        ("_sizer.runHoldOnly();", "_sizer.ReportOptions();"),
        ("hold_margin = margin;", "#if 0\nhold_margin = margin;\n#endif"),
        ('design->evalTclString("repair_timing', '// design->evalTclString("repair_timing'),
        ("to_string(hold_margin)", "to_string(other_margin)"),
    ],
)
def test_hold_contract_needs_parse_validation_dispatch_and_consumption(before, after):
    with pytest.raises(ValueError, match="Sizer hold"):
        generator.sizer_options(_SOURCE.replace(before, after))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("rc == 1;", "rc == 0;"),
        ('"-unused"', '"-use_gr_rc"'),
        ("rc != 0 && rc != 1", "rc != 0"),
        ("refreshOpenStaParasitics(true);", "/* refreshOpenStaParasitics(true); */"),
        ("!use_gr_rc ||", "true ||"),
        (
            "refreshOpenStaParasitics(true);",
            "#ifdef OPTIONAL_RC\nrefreshOpenStaParasitics(true);\n#endif",
        ),
        ("return;", ""),
        ("estimate_parasitics -global_routing", "estimate_parasitics -placement"),
    ],
)
def test_rc_mode_requires_both_native_branches(before, after):
    assert generator.sizer_options(_SOURCE.replace(before, after)) == ["hold_margin"]


@pytest.mark.parametrize(("mode", "flag"), [("placement", 0), ("global_routing", 1)])
def test_sizer_schema_to_hold_command(tmp_path, mode, flag):
    values = {"timing_opt.hold_margin": 0.135, "timing_opt.hold_rc_mode": mode}
    hold = {}
    for key, value in values.items():
        schema = lookup_schema(key)
        assert schema is not None and schema.config_target is not None
        target = schema.config_target
        assert target.config_key == "sizer"
        stage, name = target.json_path
        assert stage == "hold_stage"
        hold[name] = value
    assert tuple(hold) == sizer_native.HOLD_OPTIONS
    config = tmp_path / "sizer.json"
    config.write_text(json.dumps({"hold_stage": hold}), encoding="utf-8")
    workspace = Workspace(
        tmp_path, design=OriginDesign(name="probe", top_module="probe"), config={"sizer": config}
    )
    step = builder.build_step(
        workspace, SkippableStepEnum.TIMING_OPT.value, tmp_path / "in.def", tmp_path / "in.v"
    )
    lines = builder._hold_cmd_text(workspace, step).splitlines()
    assert [
        line for line in lines if line.startswith(("-hold_margin ", "-use_gr_rc ", "-hold_only"))
    ] == [f"-use_gr_rc {flag}", "-hold_margin 0.135", "-hold_only"]
