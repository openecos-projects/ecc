# chipcompiler.data

Data owns design and workspace models, file formats, read-only projections and domain
policies. Keep tool execution, subprocesses and CLI output outside this package.

## Layout

- pdk/ owns process descriptions and installation profiles. flow/ owns flow vocabulary,
  planning and ledger parsing. workspace/ owns workspace models, configuration and paths.
  step/ owns directory names, metrics and result projection. handshake/ owns request and
  response types and codecs.
- signoff/ owns ancestry records and read-only evidence checks. tool/ owns the
  manifest model, built-in tool identities and config reads. It can read plugin
  declarations without loading executable code or changing package paths.
- artifacts/ owns shared artifact names, SPEF units and discovery, dataset paths
  and read-only geometry and GDS records. Verification of a published response
  belongs to storage. QoR interpretation belongs to analysis.
- A top-level module is a concept that needs only one module. The existing prefixed groups
  (`parameter*`, `param_keys`, `step_*`) are covered by the root Module Layout rule.

## Imports

- Domain implementations must never import storage, runtime, engine, cli, project,
  analysis, tools, replay, rtl2gds or params. This includes dynamic imports, local
  imports and TYPE_CHECKING blocks.
- Only explicit compatibility exports at former public paths may point to storage.
  Keep those files declarative. Import domain implementations directly in this package.
- Import tool identities and manifests from data.tool. Tool loading belongs to tools.registry.
- Importing chipcompiler.data loads workspace/. Keep imports on the CLI startup path cheap.

## Tests

Under test/data/. Use a unique test basename or a test directory of the package's own.
