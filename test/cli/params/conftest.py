"""CLI parameter-output expectations from the production catalog."""

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.params import list_schemas


@pytest.fixture
def semantic_parameter_ids():
    return [schema.param for schema in list_schemas() if not schema.has_direct_target]


@pytest.fixture
def synthesis_parameter_ids():
    return [schema.param for schema in list_schemas() if schema.applies in {"synthesis", "all"}]


@pytest.fixture
def ready_project(tmp_path, minimal_ics55_pdk_factory):
    """A new ecc.toml project whose PDK root is accepted."""
    project = tmp_path / "project"
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    assert cli_main.run(["init", str(project)]) == 0
    config = project / "ecc.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace('root = ""', f'root = "{pdk}"'),
        encoding="utf-8",
    )
    return project
