# CI queue controller

This package owns the server-side admission queue for GitHub PR CI. It is not
part of the ECC runtime. Use only the Python standard library and the local gh
login; never execute PR code, copy credentials, alter check results, or cancel
runs. Its only GitHub write is approving the dedicated admission environment.

Hold a slot for the complete workflow attempt. Persist admission before the
approval request, reconcile against GitHub after restarts, and fail closed on
API/state errors. Keep policy separate from GitHub and filesystem operations.
Tests belong in test/ci/. Operational instructions belong in this package.
