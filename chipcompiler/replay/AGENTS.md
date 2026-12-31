# chipcompiler.replay

Replay records step evidence, builds offline display data and publishes completed
attempts. Tool adapters call the capture and event hooks. The parent flow calls
completion after it determines the step outcome and owns all flow ledger writes.

- Replay implementations may import only other Replay implementations, domain
  data and foundation modules. Use `data.artifacts` for report names, SPEF units
  and read-only geometry and GDS metadata.
- Tool adapters supply the database opener, metrics operations, verified input
  geometry resolver and SPEF reader at execution time. Direct Python callers get
  the same defaults through `compat.replay`. The public initializer binds those
  providers lazily. Freeze input bundles with independent inodes; never hardlink
  sealed generations. Final references bind the producing step's output in place.
- Native capture is worker-only. Analysis, storage and parent completion consume
  recorded artifacts. Keep capture settings in `settings.py` and shared binary
  wire definitions in `binary/format.py`.
- Keep subsystem tests in `test/replay/test_replay_<area>.py`. Adapter-specific
  tests belong with the tool, including the Yosys Replay Tcl tests.
