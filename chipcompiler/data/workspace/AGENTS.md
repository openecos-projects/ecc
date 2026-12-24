# chipcompiler.data.workspace

This package owns workspace models, step layout, configuration, parameters, file
transactions, design inputs, timing constraints, read-only loading and fork planning.
The shared fork plan describes retained inputs and reset steps for preview and execution.

- Keep models, paths and configuration derivation in their own modules. Keep __init__.py
  limited to public exports. Importing chipcompiler.data loads this package.
- Workspace creation, recovery during loading and rerun persistence belong to
  chipcompiler.storage.workspace. Flow execution preferences persist in storage.ledger.
  Keep legacy loader and execution imports as compatibility exports.
- Whole-workspace orchestration, including update, reset, derive and archive, belongs to
  chipcompiler.engine.workspace.
- Place tests under test/data/test_workspace_<module>.py.
