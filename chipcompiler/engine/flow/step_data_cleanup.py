"""Retire scratch only after all consumers have committed this attempt."""

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from chipcompiler.data import StateEnum
from chipcompiler.data.flow.controls import keep_step_data
from chipcompiler.data.types import StepEnum

logger = logging.getLogger(__name__)


@dataclass
class PublicationReceipt:
    ledger: bool = False
    artifacts: bool = False
    qor: bool = False
    checklist: bool = False
    replay: bool = False
    display: bool = False
    snapshot: bool = False

    @property
    def safe_to_discard(self) -> bool:
        return all(
            (
                self.ledger,
                self.artifacts,
                self.qor,
                self.checklist,
                self.replay,
                self.display,
                self.snapshot,
            )
        )


def cleanup_step_data(workspace, step, state: StateEnum, receipt: PublicationReceipt) -> None:
    if (
        state != StateEnum.Success
        or not receipt.safe_to_discard
        or keep_step_data(workspace)
        or step.name == StepEnum.DEFVIEW
        or not step.directory
        or not step.data.dir
    ):
        return
    directory = Path(step.directory)
    data = Path(step.data.dir)
    try:
        if (
            directory.is_symlink()
            or data.is_symlink()
            or directory.resolve().parent != Path(workspace.directory).resolve()
            or data != directory / "data"
            or data.resolve() != directory.resolve() / "data"
        ):
            logger.warning("Refusing to retire noncanonical step data %s", data)
            return
        if not data.is_dir():
            return
        retired = directory / f".data-retired-{uuid4().hex}"
        data.rename(retired)
        try:
            data.mkdir()
        except OSError:
            if not data.exists():
                retired.rename(data)
            raise
        shutil.rmtree(retired)
    except (OSError, RuntimeError) as error:
        logger.warning("Cannot retire step data %s: %s", data, error)
