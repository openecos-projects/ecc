# chipcompiler.replay

Replay records step evidence, builds offline display data and publishes completed
attempts. Tool adapters call the capture and event hooks. The parent flow calls
completion after it determines the step outcome and owns all flow ledger writes.

- Keep the package initializer cheap. Import the required Replay module at the
  call site.
- Keep native database initialization in worker-side capture functions. Analysis,
  storage and parent-side completion operate on recorded artifacts.
- Tool adapters must import Replay hooks inside their call sites. A module-level
  import of `chipcompiler.replay` from `chipcompiler.tools` creates a dependency
  cycle. Shared path helpers live in `chipcompiler.utility.path`.
- Shared geometry and checker snapshot helpers belong in `chipcompiler.tools`.
- Keep subsystem tests in `test/replay/test_replay_<area>.py`. Adapter-specific
  tests belong with the tool, including the Yosys Replay Tcl tests.
