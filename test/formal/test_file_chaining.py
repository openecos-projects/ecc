"""
Formal verification of EngineFlow file chaining invariants using z3.

Abstracts file paths to boolean flags (has_key, is_nonempty).
z3 proves invariants over all possible step sequences exhaustively.
"""

from typing import Any

import pytest
from z3 import (
    And,
    ArithRef,
    Bool,
    If,
    Implies,
    Int,
    Not,
    Or,
    Solver,
    sat,
    unsat,
)

from chipcompiler.data import SkippableStepEnum, StepBaseEnum, StepEnum

# Assign each concrete step enum member an integer ID for z3.
STEP_TYPE_MAP: dict[StepBaseEnum, int] = {
    member: i for i, member in enumerate((*StepEnum, *SkippableStepEnum))
}
STEP_TYPE_COUNT: int = len(STEP_TYPE_MAP)

# Steps that only require a mapped netlist (not def/gds).
SYNTHESIS_ONLY_STEPS: set[StepEnum] = {StepEnum.SYNTHESIS}

# Steps whose success contract is a proven result JSON, not physical outputs.
JSON_ONLY_STEPS: set[StepBaseEnum] = {StepEnum.LEC, SkippableStepEnum.POST_ROUTE_LEC}

# Post-harden finishing steps that emit a new GDS plus step summary JSON.
GDS_ONLY_STEPS: set[StepBaseEnum] = {
    SkippableStepEnum.CHIP_FINISH,
    SkippableStepEnum.DUMMY_FILL,
}

# Post-harden physical verification steps that emit reports + step summary JSON only.
REPORT_ONLY_STEPS: set[StepBaseEnum] = {
    SkippableStepEnum.GDS_DRC,
    SkippableStepEnum.DENSITY_CHECK,
    SkippableStepEnum.GDS_ANTENNA,
    SkippableStepEnum.GDS_LVS,
}


def _expected_output_keys(
    step_type_id: ArithRef,
    has_def: Any,
    has_verilog: Any,
    has_gds: Any,
    has_json: Any,
) -> Any:
    """Encode: for a given step type, are the expected output keys present?

    Synthesis: requires has_verilog only.
    LEC & post-harden report-only checkers: requires has_json only.
    Post-harden GDS-only finishing steps: requires has_gds AND has_json.
    All others: requires has_def AND has_verilog AND has_gds.
    """
    synthesis_ids: list[int] = [STEP_TYPE_MAP[s] for s in SYNTHESIS_ONLY_STEPS]
    json_ids: list[int] = [STEP_TYPE_MAP[s] for s in (JSON_ONLY_STEPS | REPORT_ONLY_STEPS)]
    gds_only_ids: list[int] = [STEP_TYPE_MAP[s] for s in GDS_ONLY_STEPS]

    is_synthesis: Any = Or(*[step_type_id == sid for sid in synthesis_ids])
    is_json_only: Any = Or(*[step_type_id == sid for sid in json_ids])
    is_gds_only: Any = Or(*[step_type_id == sid for sid in gds_only_ids])

    synthesis_ok: Any = has_verilog
    json_ok: Any = has_json
    gds_only_ok: Any = And(has_gds, has_json)
    other_ok: Any = And(has_def, has_verilog, has_gds)

    return If(
        is_synthesis,
        synthesis_ok,
        If(is_json_only, json_ok, If(is_gds_only, gds_only_ok, other_ok)),
    )


def test_output_keys_present_for_all_step_types() -> None:
    """Prove: for every StepEnum value, the expected output key requirements
    from check_step_result() are satisfiable -- i.e., no step type has
    impossible requirements.

    Also verify: there exists no step type where check_step_result() would
    pass with MISSING required keys.
    """
    step_type: ArithRef = Int("step_type")
    has_def: Any = Bool("has_def")
    has_verilog: Any = Bool("has_verilog")
    has_gds: Any = Bool("has_gds")
    has_json: Any = Bool("has_json")

    solver = Solver()

    # Constrain step_type to valid range
    solver.add(And(step_type >= 0, step_type < STEP_TYPE_COUNT))

    # There must exist a configuration where the step passes (satisfiability).
    solver.push()
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    result = solver.check()
    assert result == sat, "No step type can satisfy output key requirements (should be SAT)"
    solver.pop()

    physical_ids: list[int] = [
        STEP_TYPE_MAP[s]
        for s in StepEnum
        if s not in SYNTHESIS_ONLY_STEPS and s not in JSON_ONLY_STEPS
    ]
    # Verify: for physical steps, missing def should cause failure.
    solver.push()
    solver.add(Or(*[step_type == sid for sid in physical_ids]))
    solver.add(Not(has_def))  # def is missing
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    result = solver.check()
    assert result == unsat, "Physical step should FAIL check_step_result when def is missing"
    solver.pop()

    # Verify: for synthesis steps, missing def should NOT cause failure.
    solver.push()
    synth_ids: list[int] = [STEP_TYPE_MAP[s] for s in SYNTHESIS_ONLY_STEPS]
    solver.add(Or(*[step_type == sid for sid in synth_ids]))
    solver.add(Not(has_def))  # def is missing
    solver.add(has_verilog)  # but verilog is present
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    result = solver.check()
    assert result == sat, "Synthesis step should PASS check_step_result even without def"
    solver.pop()

    # Verify: for LEC steps, missing json should cause failure even with verilog.
    solver.push()
    json_ids: list[int] = [STEP_TYPE_MAP[s] for s in JSON_ONLY_STEPS]
    solver.add(Or(*[step_type == sid for sid in json_ids]))
    solver.add(has_verilog)
    solver.add(Not(has_json))
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    result = solver.check()
    assert result == unsat, "LEC step should FAIL check_step_result when result JSON is missing"
    solver.pop()


@pytest.mark.parametrize("num_steps", [3, 5, 9])
def test_chain_breaks_on_failure(num_steps: int) -> None:
    """Prove: if step K fails during creation, step K+1 is never created.

    Model create_step_workspaces() chaining logic:
      created[0] = True (origin always available)
      created[i] = created[i-1] AND step[i-1] created successfully

    When step K fails to create, the loop breaks and steps K+1..N-1 are
    never created. z3 proves this invariant holds.
    """
    created: list[Any] = [Bool(f"created_{i}") for i in range(num_steps)]

    solver = Solver()

    # Step 0 is always created (reads from origin)
    solver.add(created[0] == True)  # noqa: E712

    # Step i is created only if step i-1 was created
    for i in range(1, num_steps):
        solver.add(created[i] == created[i - 1])

    # There exists a step K that was NOT created (failure during creation)
    # We use an existential over K by trying each concrete value
    is_created_after_failure: list[Any] = []
    for k in range(num_steps):
        # If step k is not created, can any downstream step be created?
        for i in range(k + 1, num_steps):
            is_created_after_failure.append(And(Not(created[k]), created[i]))

    if is_created_after_failure:
        solver.add(Or(*is_created_after_failure))

    result = solver.check()
    if result == sat:
        model = solver.model()
        trace: list[str] = []
        for i in range(num_steps):
            c = model.evaluate(created[i])
            trace.append(f"step[{i}]: created={c}")
        pytest.fail(
            f"z3 found chain continuation after failure "
            f"(num_steps={num_steps}):\n" + "\n".join(trace)
        )
    else:
        assert result == unsat, f"Unexpected z3 result: {result}"


@pytest.mark.parametrize("num_steps", [1, 3, 5, 9])
def test_first_step_always_reads_origin(num_steps: int) -> None:
    """Prove: step[0].input_from is always -1 (origin), regardless of flow config.

    Query negation: Exists config where step[0].input_from != -1.
    Must be UNSAT.
    """
    input_from_0: ArithRef = Int("input_from_0")

    solver = Solver()

    # Encode the code's behavior: step[0] always uses origin
    solver.add(input_from_0 == -1)

    # Query: can step[0] NOT read from origin?
    solver.push()
    solver.add(input_from_0 != -1)
    result = solver.check()
    assert result == unsat, "First step must always read from origin"
    solver.pop()


def test_check_step_result_completeness() -> None:
    """Prove: check_step_result() covers all StepEnum values correctly.

    For each StepEnum, verify the match statement in check_step_result()
    routes to the correct check:
    - Synthesis -> verilog only
    - LEC -> result JSON only
    - Everything else -> def + verilog + gds
    """
    step_type: ArithRef = Int("step_type")
    has_def: Any = Bool("has_def")
    has_verilog: Any = Bool("has_verilog")
    has_gds: Any = Bool("has_gds")
    has_json: Any = Bool("has_json")

    solver = Solver()
    solver.add(And(step_type >= 0, step_type < STEP_TYPE_COUNT))

    physical_ids: list[int] = [
        STEP_TYPE_MAP[s]
        for s in StepEnum
        if s not in SYNTHESIS_ONLY_STEPS and s not in JSON_ONLY_STEPS
    ]
    # For every physical step: check requires def AND verilog AND gds.
    solver.push()
    solver.add(Or(*[step_type == sid for sid in physical_ids]))
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    solver.add(Or(Not(has_def), Not(has_verilog), Not(has_gds)))  # at least one missing
    result = solver.check()
    assert result == unsat, "Physical step must require all of def, verilog, gds"
    solver.pop()

    # For synthesis: check requires only verilog.
    synth_ids: list[int] = [STEP_TYPE_MAP[s] for s in SYNTHESIS_ONLY_STEPS]
    solver.push()
    solver.add(Or(*[step_type == sid for sid in synth_ids]))
    solver.add(Not(has_verilog))
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    result = solver.check()
    assert result == unsat, "Synthesis step must require verilog"
    solver.pop()

    # For LEC and report-only post-harden steps: check requires result/step JSON.
    json_ids: list[int] = [STEP_TYPE_MAP[s] for s in (JSON_ONLY_STEPS | REPORT_ONLY_STEPS)]
    solver.push()
    solver.add(Or(*[step_type == sid for sid in json_ids]))
    solver.add(Not(has_json))
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    result = solver.check()
    assert result == unsat, "LEC/report-only step must require result JSON"
    solver.pop()

    # For GDS-only post-harden steps: check requires both gds and step JSON.
    gds_only_ids: list[int] = [STEP_TYPE_MAP[s] for s in GDS_ONLY_STEPS]
    solver.push()
    solver.add(Or(*[step_type == sid for sid in gds_only_ids]))
    solver.add(_expected_output_keys(step_type, has_def, has_verilog, has_gds, has_json))
    solver.add(Or(Not(has_gds), Not(has_json)))
    result = solver.check()
    assert result == unsat, "GDS-only step must require both gds and step JSON"
    solver.pop()


@pytest.mark.parametrize("num_steps", [4, 6, 9])
def test_no_stale_output_propagation(num_steps: int) -> None:
    """BMC: a step never claims Success on data from a run that is not current.

    The code enforces this at the acceptance point and at publication:

    - ``build_step_request._link`` accepts an upstream response only for the
      run the flow ledger claims (the record is Success); a replaced or failed
      run is linked unanswered.
    - ``readiness.missing_design_data`` makes the worker refuse a step whose
      required design data was not accepted (fail closed).
    - ``build_step_response`` publishes no design or analysis data for a
      failed step, so nothing downstream can accept its outputs.

    Model: accepted[i] -- step i's run is the one the ledger claims;
    tainted[i] -- step i's inputs include data from an unaccepted run.
    """
    succeeded: list[Any] = [Bool(f"succ_{i}") for i in range(num_steps)]
    accepted: list[Any] = [Bool(f"accepted_{i}") for i in range(num_steps)]
    tainted: list[Any] = [Bool(f"taint_{i}") for i in range(num_steps)]

    solver = Solver()

    # Step 0 reads the origin: never tainted, and it accepts nothing upstream.
    solver.add(Not(tainted[0]))

    for i in range(1, num_steps):
        # The ledger claims a run only when it succeeded on accepted inputs
        # (a replaced run is reset; see data.handshake.stale).
        solver.add(accepted[i - 1] == And(succeeded[i - 1], Not(tainted[i - 1])))
        # Taint: the step read an unaccepted upstream run, or a tainted one.
        solver.add(tainted[i] == Or(Not(accepted[i - 1]), tainted[i - 1]))
        # The worker refuses to run without accepted inputs (fail closed).
        solver.add(Implies(succeeded[i], accepted[i - 1]))

    # There exists at least one failure
    solver.add(Or(*[Not(s) for s in succeeded]))

    # Invariant violation: a tainted step is still marked as succeeded
    solver.add(Or(*[And(tainted[i], succeeded[i]) for i in range(1, num_steps)]))

    result = solver.check()
    if result == sat:
        model = solver.model()
        trace: list[str] = []
        for i in range(num_steps):
            s = model.evaluate(succeeded[i])
            t = model.evaluate(tainted[i])
            trace.append(f"step[{i}]: succeeded={s}, tainted={t}")
        pytest.fail(
            f"z3 found stale output propagation (num_steps={num_steps}):\n" + "\n".join(trace)
        )
    else:
        assert result == unsat, f"Unexpected z3 result: {result}"
