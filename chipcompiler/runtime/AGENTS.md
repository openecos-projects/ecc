# chipcompiler.runtime

Runtime owns invocation and termination records, tool protocols, process supervision,
resource observation and generic one-shot worker transport.

- Keep runtime independent of storage, tools, engine, project and application code.
  Its ECC dependencies are data, diagnostics.core and utility.
- Keep the wire constants and schema resources in protocol/. The schema links point
  to the repository contracts so wheel and frozen builds use the same definitions.
- Use utility.directory for descriptor-relative access. The caller supplies the
  error type. Generation state, publication and the ledger stay in storage.
- The engine binds step operations and owns the worker entry point. Generic worker
  transport only launches a module, forwards events and exchanges the result.
- Import canonical modules in production. The old engine and tool paths share
  their globals with these modules for existing callers and fault injection.
- Test runtime behavior in test/runtime/ and boundaries in test/formal/.
