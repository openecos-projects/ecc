# ecc_agent

This package owns the headless MCP stdio server, its local CLI and cloud HTTP
adapters, isolated local tuning sessions, and its packaged playbooks.

- Use only the Python 3.11 standard library. Keep LLM SDKs, chat loops, and
  native database builders out of this package. Use subprocesses for ECC CLI
  commands and HTTP for ECC Cloud.
- Reserve stdout for JSON-RPC 2.0 during stdio sessions. Send diagnostics to
  stderr and keep cloud credentials out of output.
- Share tool schemas and policy checks across both adapters. Guard paths
  before passing them to local commands.
- Keep each Python module under 400 lines. Put tests under `test/ecc_agent/`.
