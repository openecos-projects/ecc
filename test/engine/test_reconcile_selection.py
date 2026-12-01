import pytest

from chipcompiler.engine.reconcile import ReconcileResult, proposed_step_names


@pytest.mark.parametrize(
    ("persisted", "target", "expected"),
    [
        ((), ("place",), []),
        (("place",), ("place",), ["place"]),
        (("place",), ("place", "cts", "route"), ["place", "cts", "route"]),
        (("place", "cts"), ("place",), ["place", "cts"]),
        (("place", "lec@place"), ("place", "cts"), ["place", "lec@place", "cts"]),
    ],
)
def test_proposed_step_names_preserves_persisted_order_and_appends_target(
    persisted, target, expected
):
    probe = ReconcileResult(outcome="pending_mutation", persisted=persisted, target=target)

    assert proposed_step_names(probe) == expected
    assert (probe.persisted, probe.target) == (persisted, target)
