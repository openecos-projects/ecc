# chipcompiler.engine.flow

Scope: running a flow — the `EngineFlow` runner that builds, executes and persists the step
chain, the hooks run when a step completes, and the auditable exceptions (skips, waivers)
that let a run pass a step.

## Rules

- `runner.py` schedules and executes the flow. `workspace.py` builds the step chain and owns
  its workspace setup, state access, and output checks.
- Tool execution happens only in step workers; the runner schedules and records, it never
  calls a tool in-process (a formal guard enforces this).
- Skips and waivers are recorded in the ledger with their reason; never drop a step silently.
- `__init__.py` re-exports nothing; `EngineFlow` is re-exported from
  `chipcompiler/engine/__init__.py`.
- Retire only the current step’s scratch after a successful completion transaction and a clean publication receipt.
- Tests: `test/engine/test_flow_<module>.py`.
