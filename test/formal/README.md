# Formal Verification Tests

z3-based formal verification of the ECC chipcompiler Python codebase. Tests encode production code logic as SMT constraints and use z3 to exhaustively prove properties or find concrete counterexamples.

## How it works

Each test encodes two models:

1. **Code model** -- what the production code actually does (derived by reading the source)
2. **Spec model** -- what the code *should* do (the intended invariant)

z3 checks: "does there exist any input where these two disagree?"

- **UNSAT** = no such input exists, the property is proven for all inputs
- **SAT** = z3 found a concrete counterexample (a bug)

Tests that probe known-missing guards are marked `pytest.xfail(strict=False)`. When production code is hardened, remove the xfail to make them enforcing.

## Test files

### Six-layer architecture

`test_architecture_guard.py` scans every Python module under `chipcompiler/` except
`thirdparty/`. Run it with `pytest -q test/formal/test_architecture_guard.py`.
The branch size check needs Git history through `14c0f53f`. It includes staged,
unstaged and untracked Python files.

| Layer | Owners |
| --- | --- |
| L0 | Foundation utilities, metadata and diagnostic core |
| L1 | Domain data, tool declarations and artifact formats |
| L2 | Storage, runtime, analysis, Replay, params, rtl2gds and project records |
| L3 | Tools and project services |
| L4 | Engine and diagnostic workflows |
| L5 | CLI and external compatibility interfaces |

Import lower layers directly or use an acyclic dependency within one component.
Components on the same layer remain independent. Local and type-only imports
count. Each module is cold-imported in its own interpreter. The graph includes
registry and KLayout dispatch targets. When adding a
tool, keep its descriptor, manifest and generated index in sync.

`architecture/ownership.py` assigns canonical packages to components. Legacy
entry points have explicit L5 ownership. Register identity aliases in
`architecture/facades.py` and individual re-exports in `architecture/facades.toml`.
All facade edges participate in cycle detection. Production code imports the
implementation directly. A facade alias lets existing tests and external callers
patch the original module's globals.

### Storage and import boundaries

`test_storage_boundaries.py` checks the data and storage import graph, including imports
inside functions and type guards. It verifies that legacy aliases share their canonical
module objects and contain only declarations. `test_hardcode_guard.py` enforces the
single ledger writer in `storage/ledger/writer.py`, including recovery writes.

### `test_state_machine.py` -- EngineFlow state transitions

| Test | Method | Status |
|------|--------|--------|
| `test_no_invalid_transition_allowed` | z3 existential query over all state pairs | PASS |
| `test_success_unreachable_without_ongoing` | z3 bounded model checking (K=1..10) | PASS |
| `test_code_transition_table_matches_the_ledger_guard` | table comparison against `data.flow.ledger` | PASS |
| `test_set_state_enforces_every_transition` | real `EngineFlow.set_state` over every (old, new) pair | PASS |
| `test_is_flow_success_iff_all_success` | z3 tautology check | PASS |
| `test_clear_states_resets_all` | Real `EngineFlow` on mock workspace | PASS |
| `test_run_steps_stops_on_failure` | Parametrized over fail index 0-4 | PASS |

### `test_file_chaining.py` -- Step output chaining invariants

Abstracts file paths to boolean flags (`has_def`, `has_verilog`, `has_gds`).

| Test | Method | Status |
|------|--------|--------|
| `test_output_keys_present_for_all_step_types` | z3 satisfiability + unsatisfiability checks | PASS |
| `test_chain_breaks_on_failure` | z3 existential query over step sequences | PASS |
| `test_first_step_always_reads_origin` | z3 constraint contradiction | PASS |
| `test_check_step_result_completeness` | z3 exhaustive check over all `StepEnum` | PASS |
| `test_no_stale_output_propagation` | z3 taint propagation model | PASS |

### `test_param_merge.py` -- Parameter override merge behavior

z3 proofs that `update_parameters()` recursive dict merge is correct.

| Test | Method | Status |
|------|--------|--------|
| `test_scalar_override_wins` | z3 universally quantified over keys | PASS |
| `test_absent_keys_preserved` | z3 universally quantified over keys | PASS |
| `test_list_replaced_not_appended` | z3 universally quantified over keys | PASS |
| `test_new_key_added` | z3 universally quantified over keys | PASS |
| `test_nested_dict_merges_not_replaces` | z3 with fixed key layout | PASS |
| `test_merge_against_real_template_*` | Concrete tests against ICS55 template | PASS |

### `test_param_propagation.py` -- Parameter to tool config pipeline

Verifies parameters reach tool configs correctly through builder/helper propagation.

| Test | Method | Status |
|------|--------|--------|
| `test_key_spelling_matches_template` | String match against ICS55 template | XFAIL -- `"File list"` missing from template |
| `test_dead_defaults` | z3 proves config defaults overwritten by propagation | PASS (2 dead defaults found) |
| `test_runtime_forced_overrides` | z3 proves forced values are immutable | PASS |
| `test_propagation_z3` | z3 proves parameter reaches config field | PASS |

### `test_snapshot_fixtures.py` -- Engineering Snapshot contract fixtures

Not z3-based: cross-language contract tests against the canonical fixtures in
`fixtures/snapshot/` (ADR-0005). Asserts that a snapshot generated from a
deterministic synthetic workspace matches `v7-valid.json` byte for byte, and
that the reader rejects every `v7-invalid-*.json` fixture for its individual defect.
The v6 files remain available for older Studio releases. The GUI
consumes the same fixtures read-only through the parent repository's ECC
submodule pin.

## Running

```bash
uv run pytest test/formal/ -v
```

## SMT-LIB Export

Use `dump_smt2()` from `test.formal` to export any solver's constraints to
SMT-LIB2 format for manual review or use with other solvers (cvc5, yices2):

```python
from z3 import Solver, Int
from test.formal import dump_smt2

solver = Solver()
x = Int("x")
solver.add(x > 0, x < 10)
dump_smt2(solver, "example")  # writes test/formal/smt2/example.smt2
```

Output directory: `test/formal/smt2/` (generated on demand, not committed).

## Dependencies

- `z3-solver>=4.12` (dev dependency)

## Known bugs and findings

Documented by XFAIL tests with concrete z3 counterexamples:

### EngineFlow state machine

1. **No transition guards** (fixed) -- `set_state()` used to accept any
   `(old, new)` pair, including `Success -> Ongoing`. `set_flow_state()` now
   validates every lifecycle transition against `data.flow.ledger`'s table;
   batch resets (`clear_states`, suffix invalidation) still assign Unstart
   directly by design.
2. **Terminal states reachable without Ongoing** (fixed) -- `Unstart -> Success`
   in one step is rejected; only `Ongoing` leads to `Success` or `Invalid`.

### File chaining

3. **Silent step skip** (fixed) -- `create_step_workspaces()` used to continue
   when `create_step()` returned None, feeding stale data to downstream steps.
   It now marks the step Incomplete and stops building the chain.
4. **No taint tracking** (fixed) -- steps after a failure used to be able to
   "succeed" on stale input from a pre-failure step. A request now accepts an
   upstream response only for the run the flow ledger claims
   (`chipcompiler/data/handshake/request.py`), the worker refuses missing
   design data (`chipcompiler/data/handshake/readiness.py`), and a failed step
   publishes no data (`chipcompiler/data/handshake/response.py`).

### Parameter pipeline

5. **"File list" key missing from template** -- yosys builder reads `"File list"` via `dict.get()` but ICS55 template does not define it
6. **Dead config defaults** -- these JSON defaults are always overwritten by parameter propagation:
   - `dreamplace_ecc.json: target_density=0.8` -- overwritten with parameter default 0.2
7. **Forced overrides** -- DreamPlace runtime forces timing-only fields `with_sta`, `timing_opt_flag`, `timing_eval_flag`, `differentiable_timing_obj` off regardless of parameters
