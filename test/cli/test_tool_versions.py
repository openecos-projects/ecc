from pathlib import Path
from unittest.mock import Mock

import pytest

import chipcompiler.cli.inspection.tool_versions as tool_versions
from chipcompiler.tools.ecc_placeopt import utility as placeopt


def test_yosys_version_parses_yosys_v_output(monkeypatch):
    monkeypatch.setattr("chipcompiler.tools.yosys.utility.get_yosys_command", lambda: ["yosys"])
    monkeypatch.setattr(
        "chipcompiler.tools.yosys.utility.get_yosys_runtime", lambda: (["yosys"], {})
    )
    query_calls = []

    def fake_query(command, env=None):
        query_calls.append(command)
        return "Yosys 0.68+132 (git sha1 13b43f8c8-dirty)"

    monkeypatch.setattr(tool_versions, "_query", fake_query)

    assert tool_versions.yosys_version() == "0.68+132"
    assert query_calls == [["yosys", "-V"]]


def test_yosys_version_reports_missing_and_failed_query(monkeypatch):
    monkeypatch.setattr("chipcompiler.tools.yosys.utility.get_yosys_command", lambda: [])
    assert tool_versions.yosys_version() == "not installed"

    monkeypatch.setattr("chipcompiler.tools.yosys.utility.get_yosys_command", lambda: ["yosys"])
    monkeypatch.setattr(
        "chipcompiler.tools.yosys.utility.get_yosys_runtime", lambda: (["yosys"], {})
    )
    monkeypatch.setattr(tool_versions, "_query", lambda command, env=None: "")
    assert tool_versions.yosys_version() == "unknown"


def test_placeopt_version_reports_missing_binary(monkeypatch):
    monkeypatch.setattr(placeopt, "find_placeopt_binary", lambda: None)
    assert tool_versions.placeopt_version() == "not installed"


@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_placeopt_version_reports_failed_query(monkeypatch, failure):
    monkeypatch.setattr(placeopt, "find_placeopt_binary", lambda: Path("/opt/bin/ecc-placeopt"))
    monkeypatch.setattr(placeopt, "query_version", Mock(side_effect=failure))
    assert tool_versions.placeopt_version() == "unknown"


def test_placeopt_version_queries_the_resolved_binary(monkeypatch):
    binary = Path("/opt/bin/ecc-placeopt")
    monkeypatch.setattr(placeopt, "find_placeopt_binary", lambda: binary)
    query = Mock(return_value="1.2.3")
    monkeypatch.setattr(placeopt, "query_version", query)

    assert tool_versions.placeopt_version() == "1.2.3"
    query.assert_called_once_with(binary)


def test_klayout_version_uses_distribution_when_importable(monkeypatch):
    monkeypatch.setattr("chipcompiler.tools.klayout_tool.utility.is_eda_exist", lambda: True)
    monkeypatch.setattr(
        "chipcompiler.cli.core.version_info.distribution_version", lambda dist: "0.30.2"
    )
    assert tool_versions.klayout_version() == "0.30.2"

    monkeypatch.setattr("chipcompiler.tools.klayout_tool.utility.is_eda_exist", lambda: False)
    assert tool_versions.klayout_version() == "not installed"


def test_kepler_version_uses_the_resolved_runtime_and_sanitized_environment(monkeypatch):
    monkeypatch.setattr(
        "chipcompiler.tools.kepler_formal.utility.get_kepler_formal_runtime",
        lambda: (["/opt/kepler/kepler-formal"], {"PATH": "/opt/bin"}),
    )
    calls = []

    def query(command, env=None):
        calls.append((command, env))
        return "kepler-formal 0.3.0\nAdditional build information"

    monkeypatch.setattr(tool_versions, "_query", query)

    assert tool_versions.kepler_formal_version() == "kepler-formal 0.3.0"
    assert calls == [(["/opt/kepler/kepler-formal", "--version"], {"PATH": "/opt/bin"})]


def test_kepler_version_distinguishes_missing_and_failed_queries(monkeypatch):
    monkeypatch.setattr(
        "chipcompiler.tools.kepler_formal.utility.get_kepler_formal_runtime", lambda: ([], {})
    )
    assert tool_versions.kepler_formal_version() == "not installed"
    monkeypatch.setattr(
        "chipcompiler.tools.kepler_formal.utility.get_kepler_formal_runtime",
        lambda: (["kepler-formal"], {}),
    )
    monkeypatch.setattr(tool_versions, "_query", lambda command, env=None: "")
    assert tool_versions.kepler_formal_version() == "unknown"
