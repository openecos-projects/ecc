"""Whether a value a tool used is the default nobody set."""

from types import SimpleNamespace

from chipcompiler.params import PARAM_SOURCES_KEY, WORKSPACE_PARAM_OVERRIDES_KEY, lookup_schema
from chipcompiler.params.evidence import is_untouched_default

DENSITY = "place.target_density"


def _workspace(**parameters):
    return SimpleNamespace(parameters=SimpleNamespace(data={"pdk": "ics55", **parameters}))


def test_the_default_nobody_set():
    assert is_untouched_default(_workspace(), DENSITY, "placement", 0.4)


def test_a_value_a_layer_set_is_not_a_default_even_when_it_equals_it():
    created = _workspace(**{PARAM_SOURCES_KEY: {f"placement:{DENSITY}": "cli"}})
    edited = _workspace(
        **{WORKSPACE_PARAM_OVERRIDES_KEY: [{"key": DENSITY, "step": "placement", "value": 0.4}]}
    )

    assert not is_untouched_default(created, DENSITY, "placement", 0.4)
    assert not is_untouched_default(edited, DENSITY, "placement", 0.4)


def test_a_placement_override_leaves_the_macro_seed_at_its_default():
    seed = lookup_schema("place.random_seed")
    assert seed is not None
    created = _workspace(**{PARAM_SOURCES_KEY: {f"placement:{seed.param}": "cli"}})
    assert not is_untouched_default(created, seed.param, "placement", seed.default)
    assert is_untouched_default(created, seed.param, "macro_placement", seed.default)


def test_another_value_than_the_default_was_chosen_whatever_the_recorded_source():
    assert not is_untouched_default(_workspace(), DENSITY, "placement", 0.3)


def test_an_unknown_parameter_or_unreadable_parameters_are_not_defaults():
    assert not is_untouched_default(_workspace(), "place.no_such_parameter", "placement", 0.4)
    assert not is_untouched_default(SimpleNamespace(), DENSITY, "placement", 0.4)
