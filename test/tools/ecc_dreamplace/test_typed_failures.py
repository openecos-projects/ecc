from unittest.mock import Mock

import pytest

from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule


@pytest.mark.parametrize(
    "name,code",
    [
        ("GpuInitFailure", "tool.gpu_runtime_failed"),
        ("PlacementInfeasible", "placement.area_or_density_infeasible"),
        ("NumericalDivergence", "placement.numerical_divergence"),
    ],
)
def test_shared_execution_boundary_preserves_typed_errors(name, code, monkeypatch):
    import dreamplace.exceptions as exceptions

    failure = getattr(exceptions, name)(
        "native error", solver_started=name != "GpuInitFailure", facts={"iteration": 2}
    )
    module = object.__new__(DreamplaceModule)
    execute = Mock(side_effect=failure)
    monkeypatch.setattr(module, "_execute", execute)
    with pytest.raises(StepDiagnosticError) as caught:
        module.run_macro_placement()
    execute.assert_called_once()
    assert caught.value.__cause__ is failure
    assert caught.value.error.to_dict() == {
        "code": code,
        "message": "native error",
        "kind": "tool_error",
        "confidence": "confirmed",
        "substage": failure.phase,
        "facts": {
            "rule_id": failure.rule_id,
            "phase": failure.phase,
            "iteration": 2,
            "solver_started": failure.solver_started,
        },
    }


def test_exception_name_alone_is_not_trusted(monkeypatch):
    module = object.__new__(DreamplaceModule)
    impostor = type("GpuInitFailure", (RuntimeError,), {})
    monkeypatch.setattr(module, "_execute", Mock(side_effect=impostor("untrusted")))
    with pytest.raises(impostor):
        module.run_placement()
