"""The shipped iRT option table must follow ECC's gitlink, not a wheel label."""

from types import SimpleNamespace

import pytest

from chipcompiler.data.config_params import irt
from chipcompiler.data.config_params.capabilities import recommendation_allowed
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.workspace.parameters import first_parameter_reader, workspace_param_step
from scripts import parameter_capabilities as generator


def test_irt_contract_matches_native_pin_and_consumers():
    if not (generator.ROOT / ".git").exists():
        pytest.skip("a source archive has no native gitlink")
    assert generator.revision() == irt.SOURCE_VERSION, (
        "run python scripts/parameter_capabilities.py"
    )
    if generator.repository().is_dir():
        assert generator.OUTPUT.read_text(encoding="utf-8") == generator.render()


def test_generator_requires_the_json_parser_and_native_config_reader():
    parser = """
bool isFrontendKey() { return plain == "work_dir";
}
Json mergedToolOptions() { return toolSection(config_root, tool);
}
ConfigMap configMapFromJson()
{
    if (isFrontendKey(it.key())) { continue; }
    if (isIntegerOption(key)) result[key] = jsonInt32(value, key);
    else result[key] = value.get<std::string>();
}
void runRt()
{
    interface.initRT(config);
}
void runTool()
{
    const Json options = mergedToolOptions(config, tool, options_json);
    auto native_options = options;
    const ConfigMap tool_config = configMapFromJson(native_options);
    if (tool == "rt") { runRt(context, options, tool_config); }
}
"""
    native = """
void RTInterface::wrapConfig()
{
    a = RTUTIL.getConfigValue<int32_t>(config_map, "-used", 0);
    b = RTUTIL.getConfigValue<std::string>(config_map, "-work_dir", "");
}
"""
    assert generator.options(parser, native) == ["-used"]
    with pytest.raises(ValueError):
        generator.options(
            parser.replace("interface.initRT(config)", "interface.initRT({})"), native
        )


@pytest.mark.parametrize(
    ("key", "allowed"),
    [
        ("route.RT.-enable_timing", False),
        ("route.enable_timing", False),
        ("route.RT.-output_csv", False),
        ("route.RT.-thread_number", False),
        ("route.thread_number", False),
        ("route.RT.-output_inter_result", False),
        ("placement:place.num_threads", False),
        ("flow.run_analysis", False),
        ("flow.keep_step_data", False),
        ("sta.max_parallel_corners", False),
        ("route.bottom_layer", True),
        ("placement:place.target_density", True),
        ("sta:place.target_density", False),
        ("qor.profile", False),
        ("pdk.libs", False),
        ("unknown.parameter", False),
    ],
)
def test_recommendation_gate_covers_agent_and_scoped_keys(key, allowed):
    assert recommendation_allowed(key) is allowed


def test_displayed_invalidation_uses_the_actual_enabled_readers():
    schema = lookup_schema("route.bottom_layer")
    assert schema is not None
    flow = [("pre_floorplan", "ecc"), ("placement", "dreamplace"), ("routing", "ecc")]
    for index, (expected, _tool) in enumerate(flow):
        chain = flow[index:]
        rows = [{"name": name, "tool": tool} for name, tool in chain]
        workspace = SimpleNamespace(flow=SimpleNamespace(data={"steps": rows}))
        assert first_parameter_reader(schema, chain) == workspace_param_step(schema, workspace)
        assert first_parameter_reader(schema, chain) == expected
    assert first_parameter_reader(schema, [("synthesis", "yosys")]) is None
