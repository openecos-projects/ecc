"""Design resolution and loading independent of native worker construction."""

from dataclasses import replace
from unittest.mock import Mock, call, create_autospec

import pytest

from chipcompiler.data.pdk.model import PDK
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep, StepInput
from chipcompiler.data.workspace.models import OriginDesign, Workspace
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.design_input import (
    DesignInputSpec,
    EccDesignReadError,
    existing_input_path,
    load_design_into_module,
    require_design_input,
    resolve_design_input,
)
from chipcompiler.tools.ecc.module import ECCToolsModule


def test_design_prefers_gzip_and_def_and_preserves_lef_order(tmp_path):
    plain = tmp_path / "chip.def"
    compressed = tmp_path / "chip.def.gz"
    netlist = tmp_path / "chip.v"
    plain.touch()
    netlist.touch()
    assert existing_input_path(compressed) == str(plain)
    compressed.touch()
    lefs = [tmp_path / "std.lef", tmp_path / "macro.lef"]
    workspace = Workspace(
        directory=tmp_path,
        config={"db": tmp_path / "db.json"},
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=lefs),
        design=OriginDesign(top_module="chip"),
    )
    step = EccStep(name=StepEnum.STA.value, input=StepInput(def_=plain, verilog=netlist))
    spec = require_design_input(workspace, step)
    assert spec == DesignInputSpec(
        db_config=tmp_path / "db.json",
        tech_lef=tmp_path / "tech.lef",
        lefs=tuple(lefs),
        def_path=str(compressed),
        verilog_path=str(netlist),
        top_module="chip",
    )

    module = create_autospec(ECCToolsModule, instance=True)
    work, feature = tmp_path / "work", tmp_path / "feature"
    assert load_design_into_module(module, spec, work_dir=work, feature_dir=feature)
    assert module.method_calls == [
        call.init_config(db_config=tmp_path / "db.json", output_dir=work, feature_dir=feature),
        call.init_techlef(tmp_path / "tech.lef"),
        call.init_lefs(lefs),
        call.read_def(str(compressed)),
    ]


@pytest.fixture
def native_factory(monkeypatch):
    factory = Mock(return_value=create_autospec(ECCToolsModule, instance=True))
    monkeypatch.setattr(runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(runner, "EccDbModule", factory)
    return factory


def test_missing_design_and_synthesis_do_not_construct_an_engine(tmp_path, native_factory):
    workspace = Workspace(directory=tmp_path)
    netlist = tmp_path / "chip.v"
    step = EccStep(name=StepEnum.STA.value, input=StepInput(verilog=netlist))
    assert runner.create_db_engine(workspace, step) is None
    assert resolve_design_input(workspace, step) is None
    with pytest.raises(EccDesignReadError, match="DEF or Verilog"):
        require_design_input(workspace, step)

    netlist.touch()
    synthesis = replace(step, name=StepEnum.SYNTHESIS.value)
    assert resolve_design_input(workspace, synthesis) is None
    assert runner.create_db_engine(workspace, synthesis) is None
    native_factory.assert_not_called()


def test_verilog_fallback_is_not_used_for_lvs(tmp_path, native_factory):
    netlist = tmp_path / "chip.v.gz"
    netlist.touch()
    workspace = Workspace(directory=tmp_path, design=OriginDesign(top_module="chip"))
    step = EccStep(name=StepEnum.STA.value, input=StepInput(verilog=tmp_path / "chip.v"))
    spec = require_design_input(workspace, step)
    module = create_autospec(ECCToolsModule, instance=True)
    assert load_design_into_module(module, spec, work_dir="work", feature_dir="feature")
    module.read_verilog.assert_called_once_with(verilog=str(netlist), top_module="chip")

    module.reset_mock()
    assert not load_design_into_module(
        module, spec, work_dir="work", feature_dir="feature", require_def=True
    )
    module.read_verilog.assert_not_called()
    lvs = replace(step, name=StepEnum.LVS.value)
    assert runner.create_db_engine(workspace, lvs) is None
    native_factory.return_value.read_verilog.assert_not_called()
    native_factory.return_value.close.assert_called_once_with()


def test_read_exception_identifies_input_and_preserves_cause(tmp_path):
    design = tmp_path / "chip.def"
    design.touch()
    step = EccStep(name=StepEnum.STA.value, input=StepInput(def_=design))
    spec = require_design_input(Workspace(directory=tmp_path), step)
    module = create_autospec(ECCToolsModule, instance=True)
    failure = RuntimeError("missing master")
    module.read_def.side_effect = failure
    with pytest.raises(EccDesignReadError, match="DEF input: .*chip.def") as exc:
        load_design_into_module(module, spec, work_dir="work", feature_dir="feature")
    assert exc.value.__cause__ is failure


@pytest.mark.parametrize("netlist_only", [True, False])
def test_bundle_precedes_text_inputs_and_selects_read_view(tmp_path, netlist_only):
    bundle = tmp_path / "chip.edb"
    design = tmp_path / "chip.def"
    netlist = tmp_path / "chip.v"
    for path in (bundle, design, netlist):
        path.touch()
    step = EccStep(name="sta", input=StepInput(db=bundle, def_=design, verilog=netlist))
    workspace = Workspace(directory=tmp_path)
    spec = require_design_input(workspace, step, netlist_only=netlist_only)
    assert spec == DesignInputSpec("", bundle_path=bundle, netlist_only=netlist_only)
    module = create_autospec(ECCToolsModule, instance=True)
    assert load_design_into_module(module, spec, work_dir="work", feature_dir="feature")
    assert module.method_calls == [
        call.init_config(db_config="", output_dir="work", feature_dir="feature"),
        call.open_binary_netlist(bundle) if netlist_only else call.load_data(bundle),
    ]
