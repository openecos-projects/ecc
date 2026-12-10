# Diagnostics

This package owns the JSON vocabulary shared by step workers, the flow ledger,
and CLI consumers. Keep models and classification helpers independent of the
engine and CLI. Persist diagnostics through their existing owners.

Workspace preflight, plan previews and report aggregation live here. Inspect
committed files with the read-only loader and shared project/flow resolvers.
Step rules consume evidence from the current attempt. Prefer the tool's structured
reports and preserve the originating substage in worker responses. Repair plans
are read-only by default. Apply through the managed workspace or project transaction
and verify the result. Only explicit report and bundle paths receive diagnostic files.
