# chipcompiler.storage

Storage owns persisted workspaces, generation publication, verified artifact access and the
flow ledger. Import domain records, schemas and pure projections from their data modules.
Keep storage independent of runtime, engine, tools, CLI, project, analysis, replay, params
and rtl2gds. Shared directory descriptor primitives live in utility.directory.

- Keep generation paths and shared value types below the store, commit and cleanup modules.
  Preserve the lock order, descriptor checks, reader pins, durability barriers and rollback
  behavior when moving a generation operation.
- Route all flow.json writes through ledger/writer.py. Recovery and reconciliation run under
  their caller's workspace lock. Workers publish only their own response.
- Keep live manifest verification in artifacts/ and generation/. Handshake records and
  read-only codecs belong to data/handshake/.
- Import canonical modules in implementations. Legacy module aliases must share globals
  with their target, including the I/O functions used for fault injection.
- Exercise persistence contracts in test/diagnostics, test/engine and test/data. The formal
  tests check import direction and writer ownership.
