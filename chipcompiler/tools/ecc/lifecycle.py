"""Shared native tool init/run/destroy and save-stage helpers."""

from collections.abc import Callable
from contextlib import contextmanager

from chipcompiler.data.types import StateEnum
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum


def run_native_lifecycle(
    init_fn: Callable[[], object],
    run_fn: Callable[[], object],
    destroy_fn: Callable[[], object],
    *,
    before_run: Callable[[], object] | None = None,
) -> bool:
    """Run ``init -> run -> destroy`` with guaranteed teardown after successful init.

    Only an explicit ``False`` from *init_fn* or *run_fn* is treated as failure so
    legacy wrappers and test fakes returning ``None`` remain supported.
    """
    if init_fn() is False:
        return False
    try:
        if before_run is not None:
            before_run()
        return run_fn() is not False
    finally:
        destroy_fn()


def finalize_save_stage(
    sub_flow: EccSubFlow,
    *,
    saved: bool,
    on_saved: Callable[[], None] | None = None,
) -> bool:
    """Record ``save data`` state and invoke *on_saved* only when saving succeeded."""
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if saved else StateEnum.Imcomplete,
    )
    if not saved:
        return False
    if on_saved is not None:
        on_saved()
    return True


@contextmanager
def record_native_failure(subflow: EccSubFlow, *stages: EccSubFlowEnum):
    try:
        yield
    except Exception:
        for stage in stages:
            subflow.update_step(step_name=stage.value, state=StateEnum.Imcomplete)
        raise
