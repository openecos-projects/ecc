from pathlib import Path

from chipcompiler.data import EccStep, StepEnum, Workspace
from chipcompiler.tools.ecc import defview as defview_runner


class FakeModule:
    def __init__(self, *, snapshot_ok=True):
        self.snapshot_ok = snapshot_ok
        self.calls = []

    def def_save(self, def_path):
        self.calls.append(("def_save", def_path))

    def save_data(self, path, *, codec):
        self.calls.append(("save_data", path, codec))
        if self.snapshot_ok:
            path.write_bytes(b"EDB")
        return self.snapshot_ok

    def render_thumbnail_png(self, path):
        self.calls.append(("render_thumbnail_png", path))
        path.write_bytes(b"PNG")


def _workspace_and_step(tmp_path):
    step = EccStep(name=StepEnum.DEFVIEW.value)
    step.output.db = tmp_path / "defview_ecc" / "output" / "design.edb"
    step.output.def_ = tmp_path / "defview_ecc" / "output" / "design.def"
    step.output.image = tmp_path / "defview_ecc" / "output" / "design.png"
    workspace = Workspace(directory=tmp_path)
    return workspace, step


def test_run_defview_saves_def_and_geometry_snapshot(tmp_path, monkeypatch):
    workspace, step = _workspace_and_step(tmp_path)
    module = FakeModule()
    monkeypatch.setattr(defview_runner, "get_eda_instance", lambda **_kwargs: module)

    assert defview_runner.run_defview(workspace, step, None) is True
    assert [call[0] for call in module.calls] == ["def_save", "save_data", "render_thumbnail_png"]
    assert step.output.db is not None and Path(step.output.db).is_file()


def test_run_defview_fails_without_design_inputs(tmp_path, monkeypatch):
    workspace, step = _workspace_and_step(tmp_path)
    monkeypatch.setattr(defview_runner, "get_eda_instance", lambda **_kwargs: None)

    assert defview_runner.run_defview(workspace, step, None) is False


def test_run_defview_fails_when_bundle_save_fails(tmp_path, monkeypatch):
    workspace, step = _workspace_and_step(tmp_path)
    monkeypatch.setattr(
        defview_runner,
        "get_eda_instance",
        lambda **_kwargs: FakeModule(snapshot_ok=False),
    )

    assert defview_runner.run_defview(workspace, step, None) is False
