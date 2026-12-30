"""Shared fakes for iPW power-analysis tests."""

import json
from collections.abc import Callable
from pathlib import Path

from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.sta_qor import STA_POWER_REPORT_FILENAME

POWER_REPORT_TEXT = """\
Cell Internal Power  =    1.0000 mW
Net Switching Power  =    2.0000 mW
Total Dynamic Power  =    3.0000 mW
Cell Leakage Power   =    4.0000 uW
"""


class FakePowerModule:
    def __init__(self):
        self.calls = []
        self.output_dir = None
        self.emit_report = True

    def update_step_paths(self, output_dir, feature_dir):
        self.calls.append(
            ("update_step_paths", {"output_dir": output_dir, "feature_dir": feature_dir})
        )

    def feature_sammry(self, json_path):
        self.calls.append(("feature_sammry", json_path))
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
        return True

    def init_pw(
        self,
        output_dir,
        lib_paths,
        sdc_path,
        spef_path,
        replay_geometry_dir="",
        *,
        thread_number=None,
    ):
        self.calls.append(
            (
                "init_pw",
                {
                    "output_dir": output_dir,
                    "lib_paths": lib_paths,
                    "sdc_path": sdc_path,
                    "spef_path": spef_path,
                },
            )
        )
        self.output_dir = Path(output_dir)
        return True

    def run_pw(self, mode="average", *, window_ns=None):
        from chipcompiler.tools.ecc.power_artifacts import POWER_DATASET_COLUMNS

        self.calls.append(("run_pw",))
        assert self.output_dir is not None
        power_report_dir = self.output_dir / "power_reporter"
        power_dataset = power_report_dir / "power.tsv"
        if self.emit_report:
            power_report_dir.mkdir(parents=True, exist_ok=True)
            (power_report_dir / STA_POWER_REPORT_FILENAME).write_text(POWER_REPORT_TEXT)
            header = "\t".join(POWER_DATASET_COLUMNS)
            power_dataset.write_text(
                f"# mode={mode}\n{header}\n0\t\t\ta\tVDD\tVSS\t1.2\t0.4\t0.5\t0.1\n"
            )
        return power_dataset

    def destroy_pw(self):
        self.calls.append(("destroy_pw",))
        return True

    def save_data(self, path):
        Path(path).write_bytes(b"ECCDB")

    def is_db_data_exists(self, path):
        return Path(path).is_file()


class FakeSubFlow:
    def __init__(self, **_kwargs):
        self.updates = []

    def update_step(self, **kwargs):
        self.updates.append(kwargs)


def power_workspace(tmp_path, monkeypatch):
    liberty = tmp_path / "pdk.lib"
    sdc = tmp_path / "design.sdc"
    spef = tmp_path / "design.spef"
    for path in (liberty, sdc, spef):
        path.write_text("input\n", encoding="utf-8")
    sdc.write_text(SDC_INPUT_TEMPLATE)
    monkeypatch.setattr(
        ecc_runner,
        "collect_sta_signoff_items",
        lambda _workspace, _step: [
            {
                "corner": "TYP",
                "temperature": 25,
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(liberty)],
                "spef_file": str(spef),
            }
        ],
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(name="ics55", version="v2"),
    )
    workspace.parameters.data.update(SdcInputs.from_file(sdc).parameters())
    generate_timing_scripts(workspace)
    return workspace, liberty, sdc, spef


def inline_corner_runner(module) -> Callable[[list[tuple], int, Callable[[], None]], None]:
    """Execute injected corner jobs in-process on a fake module instead of spawning workers."""

    def run(tasks, _workers, check):
        for _db_config, snapshot, job, _log_path in tasks:
            check()
            assert Path(snapshot).is_file()
            assert module.init_pw(
                output_dir=job["output_dir"],
                lib_paths=job["lib_paths"],
                sdc_path=job["sdc_path"],
                spef_path=job["spef_file"],
            )
            try:
                assert module.run_pw()
            finally:
                module.destroy_pw()

    return run
