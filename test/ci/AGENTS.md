# CI control-plane tests

Own tests for repository CI orchestration, queue admission, and workflow wiring.
Use fake GitHub responses and temporary state. Tests must never contact GitHub,
approve a real deployment, cancel a run, or require native ECC tools.
