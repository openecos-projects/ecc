# chipcompiler.data.flow

This package defines flow vocabulary, insertion rules, step selection and planning. It
parses and projects home/flow.json and contains pure transformations of flow options.

- Planning code works only on step names and policies. It never needs a workspace or file.
- Ledger persistence, locking, results and recovery belong to chipcompiler.storage.ledger.
  Keep the old ledger, ledger_support and options paths as declarative compatibility exports.
- Keep chain input selection in `chain.py` shared by the engine, signoff and LEC gates.
  Follow GDS-only steps through to their input netlist when inspecting the ledger.
  Builder dispatch and the synthesis RTL lookup belong in `chipcompiler.tools.chain`.
- Validate plugin steps through `data.tool.manifests`. Ledger reads must leave the
  provider package unloaded.
- Keep __init__.py empty to avoid import cycles with workspace layout.
- Place tests under test/data/test_flow_<module>.py.
