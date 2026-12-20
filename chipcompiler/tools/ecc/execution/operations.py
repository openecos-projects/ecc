"""Database lifetime, publication and analysis callbacks shared by ECC steps."""

from collections.abc import Callable
from dataclasses import dataclass

from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlow


@dataclass(frozen=True)
class StepOperations:
    subflow: Callable[..., EccSubFlow]
    get_eda_instance: Callable[..., ECCToolsModule | None]
    save_data: Callable[..., bool]
    run_analysis: Callable[..., None]
