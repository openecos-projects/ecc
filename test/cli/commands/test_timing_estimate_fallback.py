"""Exercise estimator constraint resolution without synthesis, STA or a PDK."""

import pytest

from chipcompiler.cli.command_handlers import timing
from chipcompiler.project.config import ProjectConfig
from chipcompiler.tools.yosys.area.memory import Limits


@pytest.fixture
def estimate(tmp_path, monkeypatch):
    cfg = ProjectConfig(project_dir=str(tmp_path))
    monkeypatch.setattr(timing, "project_inputs", lambda project: (cfg, None))
    area = {
        "status": "partial",
        "clocks": {"inferredClocks": ["rtl_clk"], "confirmedClockless": False},
        "warnings": [],
        "inputDigest": "digest",
        "topModule": "top",
        "provenance": {},
        "inferredMemories": [],
    }
    monkeypatch.setattr(timing, "map_design", lambda *a, **kw: (area, None, None))
    monkeypatch.setattr(timing, "publish", lambda *a: None)

    def run(port="cfg_clk", mhz=80.0, *, clock=None, frequency=None, sdc=None, no_clock=False):
        cfg.design_clock_port = port
        cfg.design_frequency_mhz = mhz
        result = timing.estimate(
            tmp_path,
            tmp_path,
            "fast-timing-v1",
            None,
            clock,
            frequency,
            sdc,
            1,
            Limits(1, 1, 1),
            no_clock=no_clock,
        )
        summary = result["sdcSummary"]
        return (
            result["sdcSource"],
            summary["clockPort"],
            summary["targetFrequencyMhz"],
            summary["isVirtualClock"],
        )

    return run


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ("generated_from_args", "cfg_clk", 80, False)),
        ({"port": ""}, ("generated_from_args", "rtl_clk", 80, False)),
        ({"mhz": 0}, ("generated_from_args", "cfg_clk", 100, False)),
        ({"port": "", "mhz": 0}, ("auto_inferred", "rtl_clk", 100, False)),
        ({"clock": "  ", "port": " cfg_clk "}, ("generated_from_args", "cfg_clk", 80, False)),
        ({"clock": " cli ", "frequency": 50}, ("generated_from_args", "cli", 50, False)),
        ({"no_clock": True}, ("generated_from_args", None, 80, True)),
    ],
)
def test_project_clock_defaults(estimate, options, expected):
    assert estimate(**options) == expected


@pytest.mark.parametrize("content", [None, "", "  \t\n"])
def test_missing_or_blank_sdc_uses_project(estimate, tmp_path, content):
    path = tmp_path / "user.sdc"
    if content is not None:
        path.write_text(content)
    assert estimate(sdc=path) == ("generated_from_args", "cfg_clk", 80, False)


def test_user_sdc_precedes_cli_and_project(estimate, tmp_path):
    path = tmp_path / "user.sdc"
    path.write_text("create_clock -name sys -period 5 [get_ports sys_clk]\n")
    assert estimate(sdc=path, clock="cli", frequency=50) == ("user_sdc", "sys_clk", 200, False)


@pytest.mark.parametrize("mhz", [-1, float("nan")])
def test_invalid_project_frequency_is_not_discarded(estimate, mhz):
    with pytest.raises(ValueError):
        estimate(mhz=mhz)
