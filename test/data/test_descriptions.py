from chipcompiler.data.config_params import CONFIG_PARAM_SCHEMAS
from chipcompiler.data.config_params.placeopt_governance import LEGACY_PARAM_GOVERNANCE
from chipcompiler.data.parameter_schema import PARAM_REGISTRY


def test_placeopt_parameters_have_descriptions_and_governance():
    governed_prefixes = ("place.", "legalization.", "timing_opt.")
    schemas = [schema for schema in PARAM_REGISTRY if schema.param.startswith(governed_prefixes)]

    assert schemas
    assert all(schema.description.strip() for schema in schemas)
    assert {schema.param for schema in schemas} == set(LEGACY_PARAM_GOVERNANCE)
    assert all(
        schema.description.strip()
        for schema in CONFIG_PARAM_SCHEMAS
        if schema.config_target is not None
        and schema.config_target.config_key in {"placeopt", "optimization"}
    )
