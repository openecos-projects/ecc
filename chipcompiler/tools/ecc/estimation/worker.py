"""Keep native logging, global state and failures inside one disposable STA process."""

import json
import multiprocessing
import os
import sys
from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.runtime.worker.signals import arm_parent_death_signal
from chipcompiler.tools.ecc.runner import run_sta_without_spef
from chipcompiler.utility.log import redirect_stdio_to_file


def _run(workspace: Workspace, step: YosysStep, log: Path, top_paths: int) -> None:
    arm_parent_death_signal()
    os.chdir(workspace.directory)
    os.environ.pop("ECC_REPLAY_CAPTURE_DIR", None)
    redirect_stdio_to_file(str(log))
    workspace.config = workspace_config_paths(workspace.directory)
    workspace.config["dir"].mkdir()
    for key in ("db", StepEnum.STA.value):
        path = workspace.config[key]
        config = tool_config(
            Path(__file__).resolve().parents[1] / "configs", path.name, workspace.pdk
        )
        if key == StepEnum.STA.value:
            # Include met paths in each group, even when the global top N all
            # belong to one group. The native text default is violations only.
            config.setdefault("STA", {})["-slack_lesser_than"] = sys.float_info.max
        path.write_text(json.dumps(config))
    if not run_sta_without_spef(workspace, step, output_sdf=False, max_paths=top_paths):
        raise SystemExit(1)


def run(workspace: Workspace, step: YosysStep, content: bytes, top_paths: int) -> int:
    workspace.pdk.sdc = workspace.directory / "estimate.sdc"
    workspace.pdk.sdc.write_bytes(content)
    log = workspace.directory / "sta.log"
    worker = multiprocessing.get_context("spawn").Process(
        target=_run, args=(workspace, step, log, top_paths)
    )
    worker.start()
    worker.join()
    assert worker.exitcode is not None
    return worker.exitcode
