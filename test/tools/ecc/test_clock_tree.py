import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from chipcompiler.data import PDK, EccOutput, EccStep, StepEnum, Workspace
from chipcompiler.tools.ecc import clock_tree, runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot


def _workspace(tmp_path, *, enabled=True, snapshots=True):
    workspace = Workspace(directory=tmp_path)
    workspace.parameters.data["geometry"] = {"clock_tree": enabled, "snapshot": snapshots}
    return workspace


@pytest.mark.parametrize("enabled,snapshots", [(True, True), (False, True), (True, False)])
def test_clock_tree_stage_policy(tmp_path, enabled, snapshots):
    workspace = _workspace(tmp_path, enabled=enabled, snapshots=snapshots)
    assert {
        step.value: clock_tree.clock_tree_stage_for_step(workspace, step.value)
        for step in StepEnum
        if clock_tree.clock_tree_stage_for_step(workspace, step.value)
    } == (
        {name: name for name in ("post_floorplan", "cts", "filler")}
        if enabled and snapshots
        else {}
    )


@pytest.mark.parametrize("name", ["post_floorplan", "cts", "filler"])
@pytest.mark.parametrize("enabled", [True, False])
def test_runner_captures_clock_tree_before_save(tmp_path, monkeypatch, name, enabled):
    workspace = _workspace(tmp_path, enabled=enabled)
    config = tmp_path / "floorplan.json"
    config.write_text(json.dumps({"macro_placer": {}}))
    workspace.config[StepEnum.FLOORPLAN.value] = config
    step = EccStep(name=name, directory=tmp_path)
    module = Mock()
    module.feature_cts_timing.return_value = {}
    order = Mock()
    order.save_data.return_value = True
    order.attach_mock(module, "module")
    monkeypatch.setattr(runner, "get_eda_instance", lambda **_: module)
    monkeypatch.setattr(runner, "EccSubFlow", Mock())
    monkeypatch.setattr(runner, "save_data", order.save_data)
    monkeypatch.setattr(runner, "run_analysis", Mock())
    monkeypatch.setattr(runner, "save_cts_timing_feature_facts", lambda *_: True)
    monkeypatch.setattr(runner, "capture_filler_clock_tree", order.capture_filler)

    assert getattr(runner, f"run_{name}")(workspace, step) is order.save_data.return_value
    if name == "cts":
        assert module.run_cts.call_args.kwargs["capture_clock_tree"] is enabled
    elif name == "post_floorplan":
        assert module.capture_clock_tree_topology.call_args == (
            call("post_floorplan") if enabled else None
        )
    else:
        assert order.capture_filler.call_args == (
            call(workspace, step, module) if enabled else None
        )
    assert order.mock_calls[-1] == call.save_data(
        workspace=workspace,
        step=step,
        ecc_module=module,
        **({"feature_step": False} if name == "post_floorplan" else {}),
    )


@pytest.mark.parametrize(
    "name,enabled,clears", [("routing", True, True), ("cts", False, True), ("cts", True, False)]
)
def test_snapshot_clears_ineligible_clock_tree_before_writing(tmp_path, name, enabled, clears):
    workspace = _workspace(tmp_path, enabled=enabled)
    step = EccStep(name=name, output=EccOutput(db=tmp_path / "design.edb"))
    module = Mock(spec=EccDbModule)
    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"bundle")

    assert save_eccdb_snapshot(workspace, step, module)
    methods = [method for method, _, _ in module.mock_calls]
    expected = ["detach_drc_pack"] + (["clear_clock_tree"] if clears else []) + ["save_data"]
    assert methods == expected


@pytest.fixture
def filler_inputs(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    liberty = tmp_path / "typ.lib"
    sdc = tmp_path / "design.sdc"
    prepared_sdc = tmp_path / "post_cts.sdc"
    for path in (liberty, sdc, prepared_sdc):
        path.touch()
    workspace.pdk = PDK(sdc=sdc)
    sta = tmp_path / "sta.json"
    sta.write_text(
        json.dumps({"liberty": [{"corner": "TYP", "temperature": 25, "path": [str(liberty)]}]})
    )
    rcx = tmp_path / "rcx.json"
    rcx.write_text(
        json.dumps(
            {
                "output": str(tmp_path / "signoff_rcx"),
                "corners": [
                    {"name": "TYPICAL", "temperature": [25, 125], "process_file": "typ.tech"},
                    {"name": "Cworst", "temperature": [125]},
                ],
            }
        )
    )
    workspace.config.update(sta=sta, rcx=rcx)
    monkeypatch.setattr(clock_tree, "step_tcl_path", lambda *_: prepared_sdc)
    return SimpleNamespace(
        workspace=workspace,
        step=EccStep(name="filler", directory=tmp_path),
        sta=sta,
        rcx=rcx,
        liberty=liberty,
        sdc=prepared_sdc,
        clock_dir=tmp_path / "data" / "clock_tree",
        module=Mock(),
    )


def _spef_writer(inputs, names):
    def run():
        config = inputs.module.init_rcx.call_args.kwargs["config"]
        payload = json.loads(config.read_text())
        output = Path(payload["output"])
        assert output == inputs.clock_dir / "rcx"
        assert payload["compress_spef"] is True
        assert payload["corners"] == [
            {
                "name": "TYPICAL",
                "temperature": [25],
                "process_file": str(inputs.rcx.parent / "typ.tech"),
            }
        ]
        writer = output / "spef_writer"
        writer.mkdir()
        for name in names:
            (writer / name).write_text('*SPEF "IEEE 1481-1998"\n*T_UNIT 1 NS\n')
        return True

    return run


def test_filler_capture_uses_isolated_typical_rcx_and_native_sta(filler_inputs):
    inputs = filler_inputs
    name = "gcd_TYPICAL_25C.spef"
    inputs.module.run_rcx.side_effect = _spef_writer(inputs, [name])
    sta_dir = inputs.clock_dir / "sta"
    sta_dir.mkdir(parents=True)
    stale = sta_dir / "old.rpt"
    stale.touch()
    assert clock_tree.capture_filler_clock_tree(inputs.workspace, inputs.step, inputs.module)
    assert not stale.exists()
    options = inputs.module.capture_sta_clock_tree.call_args.kwargs
    assert inputs.module.capture_sta_clock_tree.call_args.args == (
        inputs.sta,
        inputs.clock_dir / "sta",
        [str(inputs.liberty)],
        inputs.sdc,
        inputs.clock_dir / "rcx" / "spef_writer" / name,
    )
    assert options == {
        "stage": "filler",
        "rc_corner": "TYPICAL",
        "liberty_corner": "TYP",
        "temperature_c": 25.0,
        "diagnostics": [f"Filler clock timing uses {name} with TYP Liberty"],
    }
    assert [method for method, _, _ in inputs.module.mock_calls] == [
        "init_rcx",
        "run_rcx",
        "destroy_rcx",
        "capture_sta_clock_tree",
    ]
    assert json.loads(inputs.rcx.read_text())["output"].endswith("/signoff_rcx")


@pytest.mark.parametrize("names", [[], ["gcd_TYPICAL_25C.spef", "other_TYPICAL_25C.spef"]])
def test_filler_rejects_missing_or_ambiguous_spef(filler_inputs, names):
    inputs = filler_inputs
    inputs.module.run_rcx.side_effect = _spef_writer(inputs, names)
    with pytest.raises(clock_tree.ClockTreeCaptureError, match="exactly one TYPICAL SPEF"):
        clock_tree.capture_filler_clock_tree(inputs.workspace, inputs.step, inputs.module)
    inputs.module.destroy_rcx.assert_called_once_with()
    inputs.module.capture_sta_clock_tree.assert_not_called()


def test_filler_rejects_missing_liberty_before_extraction(filler_inputs):
    inputs = filler_inputs
    inputs.liberty.unlink()
    with pytest.raises(clock_tree.ClockTreeCaptureError, match="Missing TYP/TYPICAL Liberty"):
        clock_tree.capture_filler_clock_tree(inputs.workspace, inputs.step, inputs.module)
    assert inputs.module.mock_calls == []


def test_filler_capture_disabled_does_not_touch_inputs(tmp_path):
    workspace = _workspace(tmp_path, enabled=False)
    module = Mock()
    assert not clock_tree.capture_filler_clock_tree(workspace, EccStep(name="filler"), module)
    assert module.mock_calls == []


def test_native_sta_capture_options(tmp_path):
    db = Mock()
    module = EccDbModule(db)
    module.capture_sta_clock_tree("sta.json", tmp_path, ["typ.lib"], "clock.sdc", "clock.spef")
    db.run_sta.assert_called_once_with(
        "sta.json",
        {
            "temp_directory_path": str(tmp_path),
            "liberty_files": ["typ.lib"],
            "min_lib_paths": [],
            "sdc_file": "clock.sdc",
            "spef_file": "clock.spef",
            "output_timing_reports": 0,
            "output_timing_features": 0,
            "output_sdf": 0,
            "timing_corner": "TYP",
            "capture_clock_tree": True,
            "clock_tree_stage": "filler",
            "clock_tree_rc_corner": "TYPICAL",
            "clock_tree_liberty_corner": "TYP",
            "clock_tree_temperature_c": 25.0,
            "clock_tree_diagnostics": [],
        },
    )


@pytest.mark.parametrize("size", [0, 20000])
def test_filler_truncated_compressed_spef_reports_capture_failure(filler_inputs, size):
    inputs = filler_inputs
    name = "gcd_TYPICAL_25C.spef.gz"

    def write_truncated_spef():
        _spef_writer(inputs, [name])()
        path = inputs.clock_dir / "rcx" / "spef_writer" / name
        path.write_bytes(gzip.compress(path.read_bytes() + b"x" * size)[:-4])
        return True

    inputs.module.run_rcx.side_effect = write_truncated_spef
    with pytest.raises(clock_tree.ClockTreeCaptureError, match="SPEF"):
        clock_tree.capture_filler_clock_tree(inputs.workspace, inputs.step, inputs.module)
    inputs.module.destroy_rcx.assert_called_once_with()
    inputs.module.capture_sta_clock_tree.assert_not_called()


@pytest.mark.parametrize("compressed", [False, True])
def test_filler_spef_encoding_keeps_legacy_plain_header_support(filler_inputs, compressed):
    inputs = filler_inputs
    name = "gcd_TYPICAL_25C.spef" + (".gz" if compressed else "")

    def write_invalid_text():
        _spef_writer(inputs, [name])()
        path = inputs.clock_dir / "rcx" / "spef_writer" / name
        payload = path.read_bytes() + b"// \xff\n"
        path.write_bytes(gzip.compress(payload) if compressed else payload)
        return True

    inputs.module.run_rcx.side_effect = write_invalid_text
    if compressed:
        with pytest.raises(clock_tree.ClockTreeCaptureError, match="Unreadable SPEF"):
            clock_tree.capture_filler_clock_tree(inputs.workspace, inputs.step, inputs.module)
        inputs.module.capture_sta_clock_tree.assert_not_called()
    else:
        assert clock_tree.capture_filler_clock_tree(inputs.workspace, inputs.step, inputs.module)
        inputs.module.capture_sta_clock_tree.assert_called_once()
