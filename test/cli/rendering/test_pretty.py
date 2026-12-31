import io
import os
from io import StringIO

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.rendering.pretty import (
    BOLD,
    GREEN,
    RED,
    RESET,
    YELLOW,
    display_key,
    render_check,
    render_generic_block,
    render_header,
    status_style,
    style,
    supports_color,
)
from chipcompiler.cli.rendering.render import _plain_value, render_plain

# ---------------------------------------------------------------------------
# Plain key-value stability tests
# ---------------------------------------------------------------------------


class TestPlainQuoting:
    def test_plain_value_no_quoting_for_simple(self):
        assert _plain_value("hello") == "hello"

    def test_plain_value_quotes_spaces(self):
        assert _plain_value("hello world") == '"hello world"'

    def test_plain_value_quotes_equals(self):
        assert _plain_value("a=b") == '"a=b"'

    def test_plain_value_escapes_backslashes(self):
        assert _plain_value("path\\to\\file") == '"path\\\\to\\\\file"'

    def test_plain_value_escapes_quotes(self):
        assert _plain_value('say "hi"') == '"say \\"hi\\""'

    def test_plain_value_writes_booleans_as_json(self):
        assert _plain_value(value=True) == "true"
        assert _plain_value(value=False) == "false"
        # A string that merely looks like a Python literal is left alone.
        assert _plain_value("True") == "True"

    def test_plain_value_writes_a_list_as_json(self):
        assert _plain_value(["Synthesis"]) == '"[\\"Synthesis\\"]"'
        assert _plain_value([4, 4]) == '"[4, 4]"'
        assert _plain_value([]) == "[]"

    def test_plain_value_writes_a_tuple_as_a_json_array(self):
        assert _plain_value(("design.top",)) == '"[\\"design.top\\"]"'

    def test_plain_value_writes_a_mapping_as_json(self):
        value = {"score": None, "gate": True, "name": "a b"}
        assert _plain_value(value) == (
            '"{\\"score\\": null, \\"gate\\": true, \\"name\\": \\"a b\\"}"'
        )

    def test_plain_collections_round_trip_through_a_json_parser(self, plain_records):
        import json

        values = {
            "steps": ["place", "Timing optimization"],
            "changed": ("design.top", "design.rtl"),
            "placements": [{"instance": "u0", "x": 1.0, "orientation": None, "fixed": True}],
            "counts": {"passed": 5, "note": 'say "hi" = ok'},
        }
        buf = StringIO()
        render_plain(({"kind": "probe", **values},), file=buf)

        (record,) = plain_records(buf.getvalue())
        assert json.loads(record["steps"]) == ["place", "Timing optimization"]
        assert json.loads(record["changed"]) == ["design.top", "design.rtl"]
        assert json.loads(record["placements"]) == values["placements"]
        assert json.loads(record["counts"]) == values["counts"]

    def test_plain_collections_stay_strict_json_for_non_finite_numbers(self, plain_records):
        """JSON has no NaN or Infinity; a strict parser must still accept the value."""
        import json

        def strict(text: str):
            def refuse(token: str):
                raise ValueError(f"not JSON: {token}")

            return json.loads(text, parse_constant=refuse)

        nan, inf = float("nan"), float("inf")
        buf = StringIO()
        render_plain(
            (
                {
                    "kind": "probe",
                    "values": [1.5, nan, inf, -inf],
                    "rows": {"slack": nan, "x": (inf, 2)},
                },
            ),
            file=buf,
        )

        (record,) = plain_records(buf.getvalue())
        assert strict(record["values"]) == [1.5, None, None, None]
        assert strict(record["rows"]) == {"slack": None, "x": [None, 2]}

    def test_plain_value_numeric(self):
        assert _plain_value(42) == "42"

    def test_plain_value_escapes_line_breaks_and_tabs(self):
        assert _plain_value("a\nb") == '"a\\nb"'
        assert _plain_value("a\r\nb") == '"a\\r\\nb"'
        assert _plain_value("a\tb") == '"a\\tb"'

    def test_plain_value_escapes_backslash_before_line_break(self):
        # A literal backslash followed by "n" must stay distinguishable from
        # an escaped newline.
        assert _plain_value("a\\nb c") == '"a\\\\nb c"'
        assert _plain_value("a\\\nb") == '"a\\\\\\nb"'

    def test_render_plain_keeps_multiline_value_on_one_line(self):
        records = (
            {"param": "sdc.clock_list", "value": "clk MAX:100\n", "source": "ecc.toml"},
            {"param": "sdc.io", "value": "# line one\n# line two\n"},
        )
        buf = StringIO()
        render_plain(records, file=buf)
        lines = buf.getvalue().splitlines()
        assert len(lines) == 2
        assert lines[0] == 'param=sdc.clock_list value="clk MAX:100\\n" source=ecc.toml'
        assert lines[1] == 'param=sdc.io value="# line one\\n# line two\\n"'

    def test_render_plain_one_record_per_line(self):
        records = (
            {"a": "1", "b": "two words"},
            {"c": "3"},
        )
        buf = StringIO()
        render_plain(records, file=buf)
        lines = [line for line in buf.getvalue().strip().split("\n") if line.strip()]
        assert len(lines) == 2
        assert "a=1" in lines[0]
        assert 'b="two words"' in lines[0]

    def test_render_plain_no_ansi(self):
        records = ({"status": "success", "path": "/tmp/x"},)
        buf = StringIO()
        render_plain(records, file=buf)
        assert "\x1b[" not in buf.getvalue()


# ---------------------------------------------------------------------------
# Display key normalization
# ---------------------------------------------------------------------------


class TestDisplayKey:
    def test_strips_cmd_suffix(self):
        assert display_key("inspect_cmd") == "inspect"

    def test_preserves_non_cmd(self):
        assert display_key("status") == "status"

    def test_replaces_underscores(self):
        assert display_key("run_dir") == "run dir"


# ---------------------------------------------------------------------------
# Color gating
# ---------------------------------------------------------------------------


class TestColorGating:
    def test_supports_color_non_tty(self):
        assert not supports_color(file=StringIO())

    def test_style_disabled(self):
        assert style("text", RED, enabled=False) == "text"

    def test_style_enabled(self):
        styled = style("text", RED, enabled=True)
        assert RED in styled
        assert RESET in styled

    def test_status_style_known_states(self):
        assert GREEN in status_style("success", color=True)
        assert RED in status_style("failed", color=True)
        assert YELLOW in status_style("pending", color=True)

    def test_status_style_unknown_passthrough(self):
        assert status_style("unknown_state", color=True) == "unknown_state"

    def test_status_style_no_color(self):
        assert status_style("success", color=False) == "success"


# ---------------------------------------------------------------------------
# Pretty header rendering
# ---------------------------------------------------------------------------


class TestPrettyHeader:
    def test_header_with_color(self):
        h = render_header("status", color=True)
        assert BOLD in h
        assert RESET in h
        assert "[status]" in h

    def test_header_without_color(self):
        h = render_header("status", color=False)
        assert "\x1b[" not in h
        assert "[status]" in h


# ---------------------------------------------------------------------------
# CLI --plain acceptance tests
# ---------------------------------------------------------------------------


class TestPlainFlagAcceptance:
    def test_init_plain(self, tmp_path, capsys):
        rc = cli_main.run(["init", str(tmp_path / "p"), "--plain"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "\x1b[" not in out
        assert "=" in out

    def test_check_plain(self, tmp_path, monkeypatch, capsys, create_cli_project):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        rc = cli_main.run(["check", "--project", project_dir, "--plain"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "\x1b[" not in out
        assert "=" in out

    def test_status_plain(self, tmp_path, capsys, create_cli_project, create_flow_json):
        project_dir = create_cli_project()
        create_flow_json(os.path.join(project_dir, "default"), profile="pretty")
        rc = cli_main.run(["status", "--project", project_dir, "--plain"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "\x1b[" not in out
        assert "status=" in out

    def test_config_plain(self, tmp_path, monkeypatch, capsys, create_cli_project):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        rc = cli_main.run(["config", "--plain", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "\x1b[" not in out


# ---------------------------------------------------------------------------
# Pretty default output structure tests
# ---------------------------------------------------------------------------


class TestPrettyDefaultOutput:
    def test_init_has_header(self, tmp_path, capsys):
        rc = cli_main.run(["init", str(tmp_path / "p")])
        assert rc == 0
        out = capsys.readouterr().out
        assert "[init]" in out

    def test_check_has_header(self, tmp_path, monkeypatch, capsys, create_cli_project):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        rc = cli_main.run(["check", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "[check]" in out
        assert out.count("  config:") == 1

    def test_status_has_header(self, tmp_path, capsys, create_cli_project, create_flow_json):
        project_dir = create_cli_project()
        create_flow_json(os.path.join(project_dir, "default"), profile="pretty")
        rc = cli_main.run(["status", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "[status]" in out
        assert out.count("  workspace id:") == 1

    def test_status_groups_steps(self, tmp_path, capsys, create_cli_project, create_flow_json):
        project_dir = create_cli_project()
        create_flow_json(
            os.path.join(project_dir, "default"),
            [
                {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:05"},
                {"name": "cts", "tool": "placeopt", "state": "Success", "runtime": "0:00:04"},
            ],
        )
        rc = cli_main.run(["status", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "synthesis (yosys)" in out
        assert "cts (placeopt)" in out

    def test_error_output_has_error_header(self, tmp_path, capsys):
        rc = cli_main.run(["check", "--project", str(tmp_path)])
        assert rc == 1
        out = capsys.readouterr().out
        assert "[error]" in out

    def test_run_summary_has_header(self, tmp_path, monkeypatch, capsys, create_cli_project):
        project_dir = create_cli_project()
        from types import SimpleNamespace

        DummyFlow_instances = []

        class DummyFlow:
            instances = DummyFlow_instances
            has_init_value = False
            run_steps_value = True

            def __init__(self, workspace):
                self.workspace = workspace
                self.added_steps = []
                self.create_called = False
                self.run_called = False
                self.workspace_steps = []
                DummyFlow.instances.append(self)

            def has_init(self):
                return False

            def add_step(self, step, tool, state):
                self.added_steps.append((step, tool, state))

            def create_step_workspaces(self):
                self.create_called = True

            def run_steps(self):
                self.run_called = True
                return True

        monkeypatch.setattr(
            "chipcompiler.storage.workspace.create_workspace",
            lambda **kw: SimpleNamespace(name="ws"),
        )
        monkeypatch.setattr("chipcompiler.engine.EngineFlow", DummyFlow)
        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
            lambda *, skip=(), lec_engine=None, **_: [("synthesis", "yosys", "Unstart")],
        )
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )

        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "[workspace]" in out
        assert "success" in out


# ---------------------------------------------------------------------------
# Regression: multi-record error rendering (Codex Round 1 finding)
# ---------------------------------------------------------------------------


class TestMultiRecordError:
    def test_render_error_two_records(self):
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        records = [
            {"error": "missing", "reason": "file not found"},
            {"error": "corrupt", "reason": "bad format"},
        ]
        render_error(records, file=buf, color=False)
        out = buf.getvalue()
        assert "[error]" in out
        assert "missing" in out
        assert "file not found" in out
        assert "corrupt" in out
        assert "bad format" in out

    def test_render_error_three_records_all_shown(self):
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        records = [
            {"kind": "error", "reason": "a"},
            {"kind": "error", "reason": "b"},
            {"kind": "error", "reason": "c"},
        ]
        render_error(records, file=buf, color=False)
        out = buf.getvalue()
        assert out.count("error") >= 3
        for reason in ("a", "b", "c"):
            assert reason in out


# ---------------------------------------------------------------------------
# Error code coloring (AC-1)
# ---------------------------------------------------------------------------


class TestErrorCodeColoring:
    def test_arbitrary_error_code_colored_red(self):
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        render_error(
            [{"error": "missing_config", "reason": "no config found"}], file=buf, color=True
        )
        out = buf.getvalue()
        assert RED in out
        assert "missing_config" in out

    def test_multiple_arbitrary_codes_colored_red(self):
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        records = [
            {"error": "workspace_failed", "reason": "bad state"},
            {"error": "config_error", "reason": "invalid toml"},
            {"error": "invalid_parameter", "reason": "bad value"},
        ]
        render_error(records, file=buf, color=True)
        out = buf.getvalue()
        for code in ("workspace_failed", "config_error", "invalid_parameter"):
            assert code in out
        assert RED in out

    def test_error_preserves_secondary_fields(self):
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        render_error(
            [{"error": "missing_config", "path": "/tmp/x", "reason": "gone"}], file=buf, color=True
        )
        out = buf.getvalue()
        assert "path:" in out
        assert "/tmp/x" in out
        assert "gone" in out

    def test_error_no_ansi_when_color_disabled(self):
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        render_error([{"error": "missing_config", "reason": "bad"}], file=buf, color=False)
        out = buf.getvalue()
        assert "\x1b[" not in out
        assert "missing_config" in out

    def test_unknown_error_code_not_white_by_default(self):
        """Unknown error codes should still be red, not white or default."""
        from chipcompiler.cli.rendering.pretty import render_error

        buf = io.StringIO()
        render_error([{"error": "unknown_code_xyz"}], file=buf, color=True)
        out = buf.getvalue()
        assert RED in out


# ---------------------------------------------------------------------------
# Shared color policy tests (Codex Round 1 finding)
# ---------------------------------------------------------------------------


class TestSharedColorPolicy:
    def test_pretty_supports_color_no_color_env(self):
        from chipcompiler.cli.rendering.pretty import supports_color

        env = {"NO_COLOR": "1"}
        assert not supports_color(env=env)

    def test_pretty_supports_color_dumb_term(self):
        from chipcompiler.cli.rendering.pretty import supports_color

        env = {"TERM": "dumb"}
        assert not supports_color(env=env)

    def test_pretty_supports_color_non_tty(self):
        from chipcompiler.cli.rendering.pretty import supports_color

        assert not supports_color(file=io.StringIO())

    def test_pretty_supports_color_machine_mode(self):
        from chipcompiler.cli.core.types import OutputMode
        from chipcompiler.cli.rendering.pretty import supports_color

        assert not supports_color(mode=OutputMode.PLAIN)

    def test_progress_supports_color_delegates(self):
        from chipcompiler.cli.rendering.progress import supports_color

        assert not supports_color(io.StringIO(), None, env={"NO_COLOR": "1"})
        assert not supports_color(io.StringIO(), None, env={"TERM": "dumb"})

    def test_log_view_uses_shared_constants(self):
        from chipcompiler.cli.inspection import log_view
        from chipcompiler.cli.rendering import pretty

        assert log_view.BOLD is pretty.BOLD
        assert log_view.RED is pretty.RED
        assert log_view.CYAN is pretty.CYAN
        assert log_view.RESET is pretty.RESET

    def test_render_result_json_sanitizes_non_finite_floats(self):
        import json

        from chipcompiler.cli.core.types import CommandResult, OutputMode
        from chipcompiler.cli.rendering.render import render_result

        buf = io.StringIO()
        render_result(
            CommandResult.ok([{"wns": float("nan"), "nested": [float("inf"), -float("inf"), 1.5]}]),
            OutputMode.JSON,
            file=buf,
        )
        assert json.loads(buf.getvalue()) == [{"wns": None, "nested": [None, None, 1.5]}]


def test_check_shows_the_no_clock_budget_and_its_warnings():
    out = StringIO()

    render_check(
        [
            {
                "project": "dec",
                "status": "checked",
                "config": "ecc.toml",
                "no_clock": True,
                "no_clock_source": "explicit",
                "no_clock_budget_ns": 10.0,
                "no_clock_budget_source": "default",
            },
            {"check": "rtl", "status": "pass", "path": "dec.v"},
            {
                "kind": "warning",
                "warning": "config_layer_diverged",
                "reason": "ecc.toml values override different project.json base values",
            },
        ],
        out,
        color=False,
    )

    assert out.getvalue() == (
        "[check]\n"
        "  project: dec\n"
        "  status: checked\n"
        "  config: ecc.toml\n"
        "  no clock: explicit, budget 10 ns (default)\n"
        "  rtl: pass\n"
        "    path: dec.v\n"
        "  warning: ecc.toml values override different project.json base values\n"
        "\n"
    )


def test_check_puts_the_inspect_command_of_a_check_below_it():
    out = StringIO()

    render_check(
        [
            {
                "project": "cnt",
                "status": "checked",
                "config": "ecc.toml",
                "inspect_cmd": "ecc status",
            },
            {"check": "rtl", "status": "pass", "path": "rtl/design.f", "inspect": "ecc check"},
        ],
        out,
        color=False,
    )

    assert out.getvalue() == (
        "[check]\n"
        "  project: cnt\n"
        "  status: checked\n"
        "  config: ecc.toml\n"
        "  inspect: ecc status\n"
        "  rtl: pass\n"
        "    path: rtl/design.f\n"
        "    inspect: ecc check\n"
        "\n"
    )


def test_a_generic_block_shows_values_without_python_literals():
    out = StringIO()

    render_generic_block(
        [
            {
                "status": "rtl_imported",
                "rtl": ["rtl/a.v", "rtl/b.v"],
                "include_dirs": None,
                "no_clock": True,
                "frequency_mhz": 100.0,
                "counts": {"passed": 2, "blocked": 0},
                "empty": [],
            }
        ],
        out,
        color=False,
    )

    assert out.getvalue() == (
        "[status]\n"
        "  status: rtl_imported\n"
        "  rtl: rtl/a.v, rtl/b.v\n"
        "  no clock: true\n"
        "  frequency mhz: 100.0\n"
        '  counts: {"passed": 2, "blocked": 0}\n'
        "  empty: []\n"
        "\n"
    )
