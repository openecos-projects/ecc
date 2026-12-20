"""Bind worker-side native Replay operations only when the database is needed."""

from chipcompiler.replay.operations import NativeCapture


def native_capture() -> NativeCapture:
    from chipcompiler.tools.ecc.metrics import build_metrics_db, save_qor_metrics
    from chipcompiler.tools.ecc.runner import create_db_engine

    return NativeCapture(create_db_engine, build_metrics_db, save_qor_metrics)
