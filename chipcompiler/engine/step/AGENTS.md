# chipcompiler.engine.step

Scope: executing one flow step — running its tool in a one-shot worker process, wiring the
step's inputs along the flow chain, and projecting its outputs.

## Rules

- Native tool initialization happens only worker-side (a formal guard enforces this).
- The worker takes its inputs only from the step's `req.json` and publishes `rsp.json`; it never
  writes the flow ledger.
- The worker module name is part of the process contract (`STEP_WORKER_MODULE`, the packaged
  `--ecc-worker` dispatch in `packaging/run_ecc.py`): rename it only together with those.
- `launch.py` owns the parent side. `process.py` binds the worker operations for each
  request and invokes `worker/runner.py`. Import wire records from `runtime.protocol.worker`.
- Keep `arbitration.py` standalone. The installer loads the file directly with only the
  standard library available.
- `__init__.py` re-exports nothing.
- The parent archives persistent debug, routing and timing evidence through
  `chipcompiler.storage.artifacts.publication` before completion.
- Tests: `test/engine/test_step_<module>.py`.
