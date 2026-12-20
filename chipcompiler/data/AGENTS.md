# chipcompiler.data

Data owns design and workspace models, file formats, read-only projections and domain
policies. Keep tool execution, subprocesses and CLI output outside this package.

## Layout

- flow/ owns flow vocabulary, planning and ledger parsing. workspace/ owns workspace
  models, configuration and paths. step/ owns directory names, metrics and result projection.
  handshake/ owns request and response types and codecs.
- signoff/ owns ancestry records and read-only evidence checks. tool/ owns the
  manifest and capability descriptors shared by tool adapters and the registry.
- A top-level module is a concept that needs only one module. The existing prefixed groups
  (`parameter*`, `param_keys`, `step_*`) are covered by the root Module Layout rule.

## Imports

- Domain implementations must never import storage, runtime, engine, cli, project,
  analysis, rtl2gds or params, even inside a function or under TYPE_CHECKING.
- Only explicit compatibility exports at former public paths may point to storage.
  Keep those files declarative. Import domain implementations directly in this package.
- Keep any remaining tool registry imports local to functions.
- Importing chipcompiler.data loads workspace/. Keep imports on the CLI startup path cheap.

## Tests

Under test/data/. Use a unique test basename or a test directory of the package's own.
