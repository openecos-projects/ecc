"""Shared fakes for iPW power-analysis tests."""

import json
import os
import time
from pathlib import Path

from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data.artifacts.names import STA_POWER_REPORT_FILENAME
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.models import OriginDesign, Workspace
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import corner_runner, power_multicorner
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.power.publication import POWER_DATASET_COLUMNS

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

    def init_pw(self, output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir=""):
        self.calls.append(
            (
                "init_pw",
                {
                    "output_dir": output_dir,
                    "lib_paths": lib_paths,
                    "sdc_path": sdc_path,
                    "spef_path": spef_path,
                    "replay_geometry_dir": replay_geometry_dir,
                },
            )
        )
        self.output_dir = Path(output_dir)
        self.replay_geometry_dir = Path(replay_geometry_dir) if replay_geometry_dir else None
        return True

    def run_pw(self, mode="average", *, window_ns=None):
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


class MultiCornerFakePowerModule(FakePowerModule):
    def __init__(self, report_by_spef: dict[str, str]):
        super().__init__()
        self.report_by_spef = report_by_spef
        self.current_spef = ""

    def init_pw(self, output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir=""):
        self.current_spef = str(spef_path)
        return super().init_pw(output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir)

    def run_pw(self, mode="average", *, window_ns=None):
        self.calls.append(("run_pw",))
        if self.replay_geometry_dir:
            spatial = self.replay_geometry_dir
            spatial.mkdir(parents=True)
            (spatial / "metadata.json").write_text(
                '{"matched_instances":1,"unresolved_instances":2}'
            )
            (spatial / "instance_power_geometry.tsv").write_text(
                "instance_name\tlx\tly\thx\thy\ttotal_power_w\ninst\t1\t2\t3\t4\t1.0\n"
            )
        assert self.output_dir is not None
        power_report_dir = self.output_dir / "power_reporter"
        power_report_dir.mkdir(parents=True, exist_ok=True)
        (power_report_dir / STA_POWER_REPORT_FILENAME).write_text(
            self.report_by_spef[self.current_spef], encoding="utf-8"
        )
        header = "\t".join(POWER_DATASET_COLUMNS)
        power_dataset = power_report_dir / "power.tsv"
        power_dataset.write_text(
            f"# mode={mode}\n{header}\n0\t\t\tinst\tVDD\tVSS\t1.2\t0.4\t0.5\t0.1\n",
            encoding="utf-8",
        )
        return power_dataset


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


def stub_power_pool(monkeypatch, module):
    """Record worker calls inline for tests of power artifacts and failures."""

    def run(_spec, handler, jobs, _workers, check):
        assert handler is power_multicorner._power_corner_worker
        check()
        return [handler(module, job) for job in jobs]

    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: 2)
    monkeypatch.setattr(power_multicorner, "run_corner_pool", run)


class _SpawnPowerModule(FakePowerModule):
    workers: int

    def install_crash_handler(self, path, disable_core):
        return True

    def init_config(self, **kwargs):
        self.update_step_paths(kwargs["output_dir"], kwargs["feature_dir"])

    def init_techlef(self, _path):
        pass

    def init_lefs(self, _paths):
        pass

    def read_def(self, path):
        self.root = Path(path).parent
        return True

    def init_pw(self, output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir=""):
        # With parallel workers, neither corner can finish until both have entered iPW.
        marker = self.root / f"{os.getpid()}.started"
        with marker.open("a") as stream:
            print(json.dumps([str(spef_path), replay_geometry_dir]), file=stream)
        deadline = time.monotonic() + 10
        while len(list(self.root.glob("*.started"))) < self.workers:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return super().init_pw(output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir)

    def close(self):
        assert self.calls.count(("destroy_pw",)) == self.calls.count(("run_pw",)) > 0
        (self.root / f"{os.getpid()}.closed").touch()


def spawned_power_worker(workers, *args):
    """Replace only native bindings in the spawned interpreter."""
    _SpawnPowerModule.workers = workers
    corner_runner.ECCToolsModule = _SpawnPowerModule
    corner_runner._corner_pool_worker(*args)
