import json
import os
import re
import shlex

import pytest

from test.flow_fixture import current_flow_document


def parse_plain_records(out: str) -> list[dict[str, str]]:
    """Parse `--plain` output (one key=value record per line) into dicts.

    All values come back as strings; compare against "3" rather than 3.
    Quoted values may span multiple physical lines (e.g. multi-line reasons),
    so lines accumulate until shlex can close the quotation.
    """
    records = []
    buffer = ""
    for line in out.splitlines():
        buffer = f"{buffer}\n{line}" if buffer else line
        try:
            fields = shlex.split(buffer)
        except ValueError:
            continue
        records.append(dict(field.split("=", 1) for field in fields))
        buffer = ""
    if buffer:
        raise ValueError(f"unparseable --plain output: {buffer!r}")
    return records


@pytest.fixture(autouse=True)
def _isolate_pdk_env(monkeypatch):
    from chipcompiler.cli.project.config import PDK_ROOT_ENV_VARS

    for env_var in PDK_ROOT_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


@pytest.fixture
def runtime_entry(monkeypatch):
    """Valid registrations with deterministic host and process identity checks."""
    from uuid import uuid4

    from chipcompiler.project import runtime_processes as processes

    monkeypatch.setattr(processes, "host_id", lambda: "local")
    monkeypatch.setattr(processes, "boot_id", lambda: "current")
    monkeypatch.setattr(processes, "_process_start_id", lambda pid: "123")
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)

    def build(project, workspace_id, *, host="local", live=True):
        run_id = str(uuid4())
        return processes.build_runtime_entry(
            project,
            project / workspace_id,
            run_id=run_id,
            runtime_id="cli-test",
            log_path=processes.default_log_path(run_id),
            identity=processes.ProcessIdentity(
                42, 42, "123", "current" if live else "previous", host
            ),
        )

    return build


@pytest.fixture
def plain_records():
    return parse_plain_records


def create_cli_project(tmp_path, name="gcd", pdk_root=None, freq=100.0):
    project_dir = tmp_path / name
    project_dir.mkdir(exist_ok=True)
    (project_dir / "rtl").mkdir(exist_ok=True)
    (project_dir / "constraints").mkdir(exist_ok=True)
    (project_dir / "runs").mkdir(exist_ok=True)

    rtl_file = project_dir / "rtl" / "gcd.v"
    rtl_file.write_text("module gcd(input clk); endmodule\n")

    if pdk_root is None:
        pdk_root = tmp_path / "ics55"
        pdk_root.mkdir(exist_ok=True)
        (pdk_root / "VERSION").write_text("ics55-v2\n")

    toml = f'''[design]
name = "{name}"
top = "{name}"
rtl = ["rtl/gcd.v"]
clock_port = "clk"
frequency_mhz = {freq}

[pdk]
name = "ics55"
root = "{pdk_root}"

[flow]
preset = "rtl2gds"
'''
    (project_dir / "ecc.toml").write_text(toml)
    return str(project_dir)


FLOW_JSON_DEFAULTS = {
    "main": [
        {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:18"},
        {"name": "floorplan", "tool": "ecc", "state": "Success", "runtime": "0:00:04"},
    ],
    "inspect": [
        {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:05"},
        {"name": "floorplan", "tool": "ecc", "state": "Success", "runtime": "0:00:03"},
        {"name": "cts", "tool": "ecc", "state": "Success", "runtime": "0:00:04"},
    ],
    "pretty": [
        {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:05"},
    ],
}


def create_flow_json(run_dir, steps=None, profile="inspect"):
    home = os.path.join(run_dir, "home")
    os.makedirs(home, exist_ok=True)
    if steps is None:
        steps = FLOW_JSON_DEFAULTS[profile]
    with open(os.path.join(home, "flow.json"), "w") as f:
        json.dump(current_flow_document(steps), f)


def create_step_dir(run_dir, step_name, tool, subdirs=None, files=None):
    step_dir = os.path.join(run_dir, f"{step_name}_{tool}")
    os.makedirs(step_dir, exist_ok=True)
    if subdirs:
        for subdir in subdirs:
            os.makedirs(os.path.join(step_dir, subdir), exist_ok=True)
    if files:
        for relpath, content in files.items():
            file_path = os.path.join(step_dir, relpath)
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            with open(file_path, "w") as f:
                f.write(content)
    return step_dir


def create_workspace_config(run_dir, files):
    config_dir = os.path.join(run_dir, "config")
    os.makedirs(config_dir, exist_ok=True)
    for name, content in files.items():
        with open(os.path.join(config_dir, name), "w") as f:
            f.write(content)


def create_cts_workspace_config(run_dir):
    create_workspace_config(
        run_dir,
        {
            "db_ecc.json": "{}",
            "cts_ecc.json": "{}",
        },
    )


def create_dreamplace_workspace_config(run_dir):
    create_workspace_config(run_dir, {"dreamplace_ecc.json": "{}"})


def create_ecc_workspace_config(run_dir, step_config):
    create_workspace_config(
        run_dir,
        {
            "db_ecc.json": "{}",
            step_config: "{}",
        },
    )


def set_flow_run(project_dir, run_line):
    """Inject or remove the legacy [flow] run line in a test ecc.toml.

    run_line is the full TOML line (e.g. 'run = "exp1"'); pass None to remove
    the key entirely.
    """
    toml_path = os.path.join(project_dir, "ecc.toml")
    with open(toml_path) as f:
        content = f.read()
    content = content.replace('run = "default"\n', "")
    if run_line is not None:
        content = content.replace('preset = "rtl2gds"\n', f'preset = "rtl2gds"\n{run_line}\n')
    with open(toml_path, "w") as f:
        f.write(content)


def has_disclosure(line):
    return bool(
        re.search(r"ecc (?:check|run|status|log|config|param)\b", line)
        or '"ecc ' in line
        or "=ecc " in line
    )


def mock_pdk_validation(monkeypatch):
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )


@pytest.fixture(autouse=True)
def _stub_run_preflight(monkeypatch):
    """CLI tests must not depend on host tools: stub the run preflight probes.

    Tests that exercise doctor/preflight logic patch probe_environment (or
    the individual probe functions) themselves, which overrides this stub.
    """
    monkeypatch.setattr(
        "chipcompiler.cli.inspection.env_probe.probe_environment",
        lambda components, *, cfg=None, include_slang=True: [],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.project.run_preflight.pdk_issues_for_config",
        lambda cfg, step_names, **kwargs: [],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.project.run_preflight.pdk_issues",
        lambda pdk, step_names, **kwargs: [],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.project.run_preflight.config_issues",
        lambda workspace, selected_steps: [],
    )


@pytest.fixture(autouse=True)
def _disable_typer_terminal_forcing(monkeypatch):
    monkeypatch.setattr("typer.rich_utils.FORCE_TERMINAL", False)


@pytest.fixture(name="create_cli_project")
def create_cli_project_fixture(tmp_path):
    def factory(name="gcd", pdk_root=None, freq=100.0):
        return create_cli_project(tmp_path, name=name, pdk_root=pdk_root, freq=freq)

    return factory


@pytest.fixture(name="create_flow_json")
def create_flow_json_fixture():
    return create_flow_json


@pytest.fixture(name="create_step_dir")
def create_step_dir_fixture():
    return create_step_dir


@pytest.fixture(name="create_workspace_config")
def create_workspace_config_fixture():
    return create_workspace_config


@pytest.fixture(name="create_cts_workspace_config")
def create_cts_workspace_config_fixture():
    return create_cts_workspace_config


@pytest.fixture(name="create_dreamplace_workspace_config")
def create_dreamplace_workspace_config_fixture():
    return create_dreamplace_workspace_config


@pytest.fixture(name="create_ecc_workspace_config")
def create_ecc_workspace_config_fixture():
    return create_ecc_workspace_config


@pytest.fixture(name="has_disclosure")
def has_disclosure_fixture():
    return has_disclosure


@pytest.fixture(name="set_flow_run")
def set_flow_run_fixture():
    return set_flow_run


@pytest.fixture(name="mock_pdk_validation")
def mock_pdk_validation_fixture(monkeypatch):
    def factory():
        mock_pdk_validation(monkeypatch)

    return factory


@pytest.fixture(name="scripted_terminal")
def scripted_terminal_fixture(monkeypatch):
    """Run the interactive editors in a terminal session typing the given keys, one read each."""
    from contextlib import contextmanager

    def factory(keys):
        scripted = iter(keys)

        @contextmanager
        def scripted_keys():
            yield lambda: next(scripted)

        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.setattr(
            "chipcompiler.cli.interactive.terminal.interactive_terminal", lambda: True
        )
        monkeypatch.setattr("chipcompiler.cli.interactive.terminal.terminal_keys", scripted_keys)

    return factory
