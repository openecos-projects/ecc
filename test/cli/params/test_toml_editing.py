import json
import os
import tomllib

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_pdk_root, set_scoped_key


class TestSetPdkRoot:
    def test_set_pdk_root_escapes_quotes_and_backslashes(self):
        text = '[pdk]\nname = "ics55"\nroot = "/old"\n'

        result = set_pdk_root(text, 'C:\\pdk "special"')

        assert result is not None
        parsed = tomllib.loads(result)
        assert parsed["pdk"]["root"] == 'C:\\pdk "special"'
        assert parsed["pdk"]["name"] == "ics55"

    def test_set_pdk_root_creates_escaped_table_when_missing(self):
        result = set_pdk_root('name = "proj"\n', 'weird "path"\\dir')

        assert tomllib.loads(result)["pdk"]["root"] == 'weird "path"\\dir'


class TestScopedTomlEdit:
    def test_set_preserves_unrelated_sections(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            original = f.read()

        cli_main.run(["param", "set", "cts.max_fanout", "16", "--project", project_dir])
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        design_section = original[original.index("[design]") : original.index("[pdk]")]
        assert design_section in after

    def test_set_preserves_comments(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content = content.replace("[design]", "[design]\n# my design")
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "set", "cts.max_fanout", "16", "--project", project_dir])
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert "# my design" in after

    def test_set_same_key_twice_has_one_assignment(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")

        cli_main.run(
            ["param", "set", "placement:place.target_density", "0.65", "--project", project_dir]
        )
        capsys.readouterr()

        cli_main.run(
            ["param", "set", "placement:place.target_density", "0.7", "--project", project_dir]
        )
        capsys.readouterr()

        with open(toml_path) as f:
            content = f.read()
        assert content.count("target_density") == 1
        assert "0.7" in content
        assert "0.65" not in content

    def test_set_then_show_still_works(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project()

        cli_main.run(["param", "set", "floorplan.core_util", "0.65", "--project", project_dir])
        capsys.readouterr()

        cli_main.run(["param", "set", "floorplan.core_util", "0.7", "--project", project_dir])
        capsys.readouterr()

        rc = cli_main.run(
            ["param", "show", "floorplan.core_util", "--project", project_dir, "--plain"]
        )
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["value"] == "0.7"


class TestIndentedTomlKeys:
    """Scoped TOML edit must handle indented assignment lines."""

    def test_set_replaces_indented_key(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.step.placement.place]\n  target_density = 0.65\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(
            ["param", "set", "placement:place.target_density", "0.7", "--project", project_dir]
        )
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert after.count("target_density") == 1
        assert "0.7" in after

    def test_set_then_show_indented(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.floorplan]\n  core_util = 0.65\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "set", "floorplan.core_util", "0.7", "--project", project_dir])
        capsys.readouterr()

        rc = cli_main.run(
            ["param", "show", "floorplan.core_util", "--project", project_dir, "--plain"]
        )
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["value"] == "0.7"

    def test_unset_removes_indented_key(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.step.placement.place]\n  target_density = 0.65\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "unset", "placement:place.target_density", "--project", project_dir])
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert "target_density" not in after

    def test_set_indented_preserves_other_sections(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += (
            "\n[params.step.placement.place]\n  target_density = 0.65\n"
            '\n[flow]\npreset = "rtl2gds"\n'
        )
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(
            ["param", "set", "placement:place.target_density", "0.7", "--project", project_dir]
        )
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert 'preset = "rtl2gds"' in after
        assert after.count("target_density") == 1


class TestMultilineTomlValues:
    """Scoped TOML edit must handle multiline array values."""

    def test_brackets_inside_strings_are_not_structure(self):
        import tomllib

        text = '[params.floorplan]\ntarget = "alu[rev"\nmode = "slide"\n'

        after = set_scoped_key(text, "params.floorplan", "target", "new")

        parsed = tomllib.loads(after)
        assert parsed["params"]["floorplan"] == {"target": "new", "mode": "slide"}

    def test_bracket_in_comment_does_not_swallow_keys(self):
        import tomllib

        text = '[params.floorplan]\ncore_margin = [2, 2] # [docs]\nmode = "slide"\n'

        after = set_scoped_key(text, "params.floorplan", "core_margin", [4, 4])

        parsed = tomllib.loads(after)
        assert parsed["params"]["floorplan"] == {"core_margin": [4, 4], "mode": "slide"}

    def test_unset_with_unbalanced_bracket_in_string(self):
        import tomllib

        text = '[pdk]\nroot = "a[\\b"\nname = "ics55"\n'

        after = remove_scoped_key(text, "pdk", "root")

        assert after is not None
        assert after is not None
        assert tomllib.loads(after) == {"pdk": {"name": "ics55"}}

    def test_set_replaces_multiline_array(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.floorplan]\ncore_margin = [\n  2,\n  2,\n]\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "set", "floorplan.core_margin", "[4, 4]", "--project", project_dir])
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert "2," not in after
        assert after.count("core_margin") == 1
        assert "[4.0, 4.0]" in after

    def test_unset_removes_multiline_array(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.floorplan]\ncore_margin = [\n  2,\n  2,\n]\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "unset", "floorplan.core_margin", "--project", project_dir])
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert "core_margin" not in after

    def test_set_multiline_then_show(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.floorplan]\ncore_margin = [\n  2,\n  2,\n]\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "set", "floorplan.core_margin", "[4, 4]", "--project", project_dir])
        capsys.readouterr()

        rc = cli_main.run(
            ["param", "show", "floorplan.core_margin", "--project", project_dir, "--plain"]
        )
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["value"] == "[4.0, 4.0]"

    def test_set_preserves_adjacent_key_after_multiline(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n[params.floorplan]\ncore_margin = [\n  2,\n  2,\n]\n  core_util = 0.5\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "set", "floorplan.core_margin", "[4, 4]", "--project", project_dir])
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert "core_util = 0.5" in after
        assert after.count("core_margin") == 1
        for line in after.splitlines():
            assert "core_margin" not in line or "core_util" not in line, (
                f"multiline replacement concatenated keys on one line: {line!r}"
            )

    """config must error on malformed/invalid CLI provenance."""

    def _setup_run_dir(self, project_dir):
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(os.path.join(run_dir, "home"), exist_ok=True)
        return run_dir

    def test_malformed_json_provenance_fails(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = self._setup_run_dir(project_dir)
        with open(os.path.join(run_dir, "home", "cli-param-overrides.json"), "w") as f:
            f.write("not valid json{")
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: [],
        )
        rc = cli_main.run(["config", "--project", project_dir, "--plain"])
        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert records[0]["error"] == "invalid_config"

    def test_non_dict_provenance_fails(self, tmp_path, capsys, monkeypatch, create_cli_project):
        project_dir = create_cli_project()
        run_dir = self._setup_run_dir(project_dir)
        with open(os.path.join(run_dir, "home", "cli-param-overrides.json"), "w") as f:
            json.dump([1, 2, 3], f)
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: [],
        )
        rc = cli_main.run(["config", "--project", project_dir, "--plain"])
        assert rc == 1

    def test_unknown_key_in_provenance_fails(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = self._setup_run_dir(project_dir)
        with open(os.path.join(run_dir, "home", "cli-param-overrides.json"), "w") as f:
            json.dump({"nonexistent.param": 42}, f)
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: [],
        )
        rc = cli_main.run(["config", "--project", project_dir, "--plain"])
        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert records[0]["error"] == "invalid_config"


class TestSafeTomlSectionParsing:
    """Scoped TOML edits must handle comments and indented headers safely."""

    def test_set_does_not_insert_before_header_like_text_in_a_string(self):
        text = '[params]\nnote = """\nheader-like text:\n[flow]\n"""\n\n[pdk]\nname = "ics55"\n'

        result = set_scoped_key(text, "params.place", "target_density", 0.7)

        assert result is not None
        parsed = tomllib.loads(result)
        assert parsed["params"]["place"]["target_density"] == 0.7
        assert parsed["params"]["note"].strip() == "header-like text:\n[flow]"
        # The new table must land before the real [pdk] header, not the
        # header-like line inside the multiline string.
        assert result.index("[params.place]") > result.index('"""')

    def test_set_matches_quoted_table_header(self):
        text = '[params."place"]\ntarget_density = 0.65\n'

        result = set_scoped_key(text, "params.place", "target_density", 0.7)

        assert result is not None
        parsed = tomllib.loads(result)
        assert parsed["params"]["place"]["target_density"] == 0.7
        assert result.count("[params") == 1

    def test_set_replaces_quoted_assignment_key(self):
        text = '[params.place]\n"target_density" = 0.65\n'

        result = set_scoped_key(text, "params.place", "target_density", 0.7)

        assert result is not None
        parsed = tomllib.loads(result)
        assert parsed["params"]["place"]["target_density"] == 0.7
        assert result.count("target_density") == 1

    def test_unset_removes_quoted_assignment_key(self):
        text = '[params.place]\n"target_density" = 0.65\nother = 1\n'

        result = remove_scoped_key(text, "params.place", "target_density")

        assert result is not None
        parsed = tomllib.loads(result)
        assert "target_density" not in parsed["params"]["place"]
        assert parsed["params"]["place"]["other"] == 1

    def test_set_ignores_commented_section_header(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n# [params.step.placement.place]\n# target_density = 0.65\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(
            ["param", "set", "placement:place.target_density", "0.7", "--project", project_dir]
        )
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert "[params.step.placement.place]" in after
        assert "target_density = 0.7" in after

    def test_set_ignores_indented_next_section_header(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content = content.replace(
            '[flow]\npreset = "rtl2gds"\n',
            "[params.step.placement.place]\ntarget_density = 0.65\n"
            '\n  [flow]\npreset = "rtl2gds"\n',
        )
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(
            ["param", "set", "placement:place.target_density", "0.7", "--project", project_dir]
        )
        capsys.readouterr()

        with open(toml_path) as f:
            after = f.read()
        assert after.count("target_density") == 1
        assert "0.7" in after
        assert 'preset = "rtl2gds"' in after

    def test_set_then_show_after_commented_header(
        self, tmp_path, capsys, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n# [params.floorplan]\n# core_util = 0.65\n"
        with open(toml_path, "w") as f:
            f.write(content)

        cli_main.run(["param", "set", "floorplan.core_util", "0.7", "--project", project_dir])
        capsys.readouterr()

        rc = cli_main.run(
            ["param", "show", "floorplan.core_util", "--project", project_dir, "--plain"]
        )
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["value"] == "0.7"

    def test_unset_ignores_commented_section_header(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content += "\n# [params.step.placement.place]\n# target_density = 0.65\n"
        with open(toml_path, "w") as f:
            f.write(content)

        rc = cli_main.run(
            ["param", "unset", "placement:place.target_density", "--project", project_dir]
        )
        assert rc == 0
        capsys.readouterr()
        with open(toml_path) as f:
            after = f.read()
        assert "target_density" in after


def test_project_apply_keeps_legacy_layer_choices_pdk_scoped() -> None:
    from chipcompiler.cli.project.project_application import _apply_text

    def apply(pdk: str):
        return _apply_text(
            f'[pdk]\nname = "{pdk}"\n',
            parsed_sets=(("route.bottom_layer", "Metal3"),),
            unsets=(),
            add_rtl=(),
            remove_rtl=(),
        )

    assert apply("sg13g2")[1] == ["route.bottom_layer"]
    assert apply("ics55")[1] == ["route.bottom_layer"]


def test_project_apply_validates_against_the_batch_final_pdk_in_any_order() -> None:
    from chipcompiler.cli.project.project_application import _apply_text

    def apply(sets):
        return _apply_text(
            '[pdk]\nname = "ics55"\n', parsed_sets=sets, unsets=(), add_rtl=(), remove_rtl=()
        )

    layer, pdk = ("route.bottom_layer", "Metal3"), ("pdk.name", "sg13g2")

    forward, reverse = apply((layer, pdk)), apply((pdk, layer))
    assert set(forward[1]) == set(reverse[1]) == {"route.bottom_layer", "pdk.name"}
    assert tomllib.loads(forward[0]) == tomllib.loads(reverse[0])


def test_dotted_edits_respect_array_of_tables_quoted_spaces_and_last_key() -> None:
    array_doc = '[[extra]]\npdk.overrides.tech = "theirs"\n'
    updated = set_scoped_key(array_doc, "pdk.overrides", "tech", "mine.lef")
    parsed = tomllib.loads(updated)
    assert parsed["extra"] == [{"pdk": {"overrides": {"tech": "theirs"}}}]
    assert parsed["pdk"] == {"overrides": {"tech": "mine.lef"}}
    assert remove_scoped_key(array_doc, "pdk.overrides", "tech") is None

    spaced_doc = '[pdk.overrides]\n" tech " = "spaced"\n'
    updated_spaced = set_scoped_key(spaced_doc, "pdk.overrides", "tech", "plain.lef")
    assert tomllib.loads(updated_spaced) == {
        "pdk": {"overrides": {" tech ": "spaced", "tech": "plain.lef"}}
    }

    only_key_doc = '[pdk.overrides]\ntech = "only.lef"\n'
    removed = remove_scoped_key(only_key_doc, "pdk.overrides", "tech")
    assert removed == ""
    assert tomllib.loads(removed) == {}


def test_toml_editor_handles_nested_arrays_nan_explicit_parents_and_malformed_input(
    tmp_path, capsys
) -> None:
    import pytest

    # Nested array element ["flow"] must not act as a [flow] header, and 1 != True.
    nested_array_doc = (
        'flow.no_clock = false\n[extra]\nrows = [\n  ["flow"]\n]\nno_clock = 1\nscore = nan\n'
    )
    updated = set_scoped_key(nested_array_doc, "flow", "no_clock", value=True)
    parsed = tomllib.loads(updated)
    assert parsed["flow"]["no_clock"] is True
    assert parsed["extra"]["no_clock"] == 1
    assert type(parsed["extra"]["no_clock"]) is int

    # Unterminated/malformed original TOML must be rejected rather than destructively rewritten.
    broken_doc = '[design]\ntop = """\n[pdk]\nname = "ics55"\n'
    with pytest.raises(ValueError, match="malformed ecc.toml"):
        set_scoped_key(broken_doc, "design", "top", "gcd")

    # Removing the last override under an explicit parent table preserves [pdk] and its comments.
    for doc, expected_text in (
        ('[pdk]\n\n[pdk.overrides]\ntech = "a.lef"\n', "[pdk]\n"),
        ('[pdk]\n# keep parent\noverrides.tech = "a.lef"\n', "[pdk]\n# keep parent\n"),
        ('[pdk] # keep parent\noverrides.tech = "a.lef"\n', "[pdk] # keep parent\n"),
    ):
        removed = remove_scoped_key(doc, "pdk.overrides", "tech")
        assert removed is not None
        assert removed == expected_text
        assert tomllib.loads(removed) == {"pdk": {}}

    # Multiline strings with 4- or 5-quote endings preserve same-line and following comments.
    for raw_val in ('"""old""""', '"""old"""""'):
        for trailing in (
            "\n# preserve comment after multiline\n",
            "  # keep same-line comment\n# keep next line\n",
        ):
            doc = f"pdk.root = {raw_val}{trailing}"
            rewritten = set_pdk_root(doc, "/new/pdk")
            assert rewritten == f'pdk.root = "/new/pdk"{trailing}'
            assert tomllib.loads(rewritten) == {"pdk": {"root": "/new/pdk"}}

    # Public `ecc pdk set-root` on dotted pdk.root updates in place without corrupting TOML.
    project = tmp_path / "proj"
    pdk_dir = tmp_path / "new_pdk"
    project.mkdir()
    pdk_dir.mkdir()
    toml_path = project / "ecc.toml"
    toml_path.write_text('pdk.root = "old"\n[design]\nname = "gcd"\n', encoding="utf-8")
    rc = cli_main.run(["pdk", "set-root", str(pdk_dir), "--project", str(project), "--plain"])
    capsys.readouterr()
    assert rc == 0
    assert tomllib.loads(toml_path.read_text(encoding="utf-8"))["pdk"]["root"] == str(pdk_dir)

    # Repeated edits on quoted dotted and quoted table keys must remain byte-for-byte stable.
    for original in ('"pdk".root = "old"\n', '[pdk]\n  "root" = "old"\n'):
        once = set_pdk_root(original, "/new/pdk")
        twice = set_pdk_root(once, "/new/pdk")
        thrice = set_pdk_root(twice, "/new/pdk")
        assert once == twice == thrice
        assert tomllib.loads(thrice) == {"pdk": {"root": "/new/pdk"}}

    # CRLF section headers, updates, insertions, and removals preserve pure CRLF line endings.
    crlf_doc = '[design]\r\nname = "demo"\r\nrtl = ["rtl/old.v"]\r\n'
    crlf_updated = set_scoped_key(crlf_doc, "design", "rtl", ["rtl/new.v"])
    assert crlf_updated == '[design]\r\nname = "demo"\r\nrtl = ["rtl/new.v"]\r\n'
    assert tomllib.loads(crlf_updated) == {"design": {"name": "demo", "rtl": ["rtl/new.v"]}}

    for raw, table, key, val in (
        ('[design]\r\ntop = "demo"\r\n', "design", "rtl", ["rtl/demo.v"]),
        ('[pdk]\r\nname = "ics55"\r\n[design]', "design", "rtl", ["rtl/demo.v"]),
        ('pdk.name = "ics55"\r\n', "pdk", "root", "/pdk"),
        ('[design]\r\ntop = "demo"\r\n', "pdk", "root", "/pdk"),
        ('[params]\r\n[design]\r\ntop = "demo"\r\n', "params.place", "target_density", 0.7),
    ):
        inserted = set_scoped_key(raw, table, key, val)
        assert "\r\n" in inserted
        assert "\n" not in inserted.replace("\r\n", "")
        parsed = tomllib.loads(inserted)
        node: object = parsed
        for seg in table.split("."):
            assert isinstance(node, dict)
            node = node[seg]
        assert isinstance(node, dict)
        assert node[key] == val

    crlf_removed = remove_scoped_key(
        '[pdk]\r\n\r\n[pdk.overrides]\r\ntech = "a.lef"\r\n', "pdk.overrides", "tech"
    )
    assert crlf_removed == "[pdk]\r\n"
    assert "\n" not in crlf_removed.replace("\r\n", "")

    # Sibling dotted key containing a quoted '=' still routes sibling edits into the parent table.
    quoted_eq_doc = '[pdk]\noverrides."a=b" = "v"\n'
    quoted_eq_updated = set_scoped_key(quoted_eq_doc, "pdk.overrides", "libs", ["a.lib"])
    assert "[pdk.overrides]" not in quoted_eq_updated
    assert tomllib.loads(quoted_eq_updated) == {
        "pdk": {"overrides": {"a=b": "v", "libs": ["a.lib"]}}
    }

    # Explicit parent table + array-of-tables declaration must raise instead of returning None.
    array_table_doc = (
        '[params.macro]\n[[params.macro.placements]]\ninstance = "U1"\nx = 1\ny = 2\n'
        'orientation = "R0"\n'
    )
    with pytest.raises(ValueError, match="cannot safely remove params.macro.placements"):
        remove_scoped_key(array_table_doc, "params.macro", "placements")
