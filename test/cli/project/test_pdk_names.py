"""``pdk.name`` accepts the PDKs with a built-in profile.

The CLI name check once listed only ``ics55`` while the built-in profiles
already covered more, so a supported PDK was rejected as unsupported. The
check now reads the built-in names; this test keeps the two from drifting.
"""

import pytest

from chipcompiler.cli.project.config import (
    SUPPORTED_PDK_NAMES,
    ProjectConfig,
    validate_project_config,
)
from chipcompiler.data.pdk import BUILTIN_PDK_NAMES


def _config(pdk_name: str) -> ProjectConfig:
    return ProjectConfig(
        design_name="gcd",
        design_top="gcd",
        design_rtl=["rtl/gcd.v"],
        design_clock_port="clk",
        design_frequency_mhz=100.0,
        pdk_name=pdk_name,
        pdk_root="",
        flow_preset="rtl2gds",
    )


def test_supported_pdk_names_are_the_builtin_profiles() -> None:
    assert SUPPORTED_PDK_NAMES == BUILTIN_PDK_NAMES


@pytest.mark.parametrize("pdk_name", sorted(BUILTIN_PDK_NAMES))
def test_builtin_pdk_names_pass_the_name_check(pdk_name: str) -> None:
    errors = validate_project_config(_config(pdk_name))

    assert not [error for error in errors if error.startswith("unsupported pdk.name")]
