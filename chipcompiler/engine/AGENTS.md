# chipcompiler.engine

Scope: running flows — step scheduling and workers, reruns, signoff, snapshots, and
operations on whole workspaces.

## Layout

- Subpackages: `identity/` (optional run-start evidence for native builds and process inputs),
  `flow/` (the flow runner), `step/` (executing one step), `snapshot/` (the
  Engineering Snapshot), `signoff/`, `workspace/` (operations on whole workspaces). A new
  module goes into the package of its concept, never beside them as a prefixed sibling.

## Imports

- Use `runtime` for process supervision, worker transport and tool protocols.
  Engine coordinates `data`, `storage`, `project`, `tools`, `rtl2gds` and `params`.
  Keep CLI imports out of engine. Use concrete modules for internal dependencies.
- Use canonical storage APIs for generation, ledger and artifact operations. The former
  engine/storage modules preserve existing imports and module identity.
- Native ECC initialization stays in worker-side call sites (enforced by a formal test).
- `engine/__init__.py` re-exports the API the CLI and the Agent use. Subpackage
  `__init__.py` files re-export nothing; add public names to `engine/__init__.py`.

## Tests

Under `test/engine/`, named `test_<package>_<module>.py`; basenames must be unique across
`test/`.
