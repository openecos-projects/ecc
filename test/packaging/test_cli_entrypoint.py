import os


class TestPackaging:
    def test_ecc_console_script_in_pyproject(self):
        import tomllib

        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        pyproject = os.path.join(project_root, "pyproject.toml")
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        assert data["project"]["scripts"]["ecc"] == "chipcompiler.cli.main:main"
        assert data["project"]["scripts"]["ecc-mcp"] == "ecc_agent.main:main"
        assert "ecc_agent" in data["tool"]["uv"]["build-backend"]["module-name"]
        assert "ecc-agent-rpc" not in data["project"]["scripts"]

    def test_pyinstaller_spec_filters_payloads_before_analysis(self):
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        spec_path = os.path.join(project_root, "ecc.spec")

        with open(spec_path, encoding="utf-8") as f:
            source = f.read()

        analysis_index = source.index("a = Analysis(")
        datas_filter_index = source.index("datas = filter_collected_payloads(datas)")
        binaries_filter_index = source.index("binaries = filter_collected_payloads(binaries)")

        assert datas_filter_index < analysis_index
        assert binaries_filter_index < analysis_index
        collect_index = source.index('"ecc_agent", exclude_datas=["**/AGENTS.md"]')
        assert collect_index < min(datas_filter_index, binaries_filter_index)
        assert source.index("hiddenimports.extend(agent_hiddenimports)") < analysis_index

    def test_pyinstaller_spec_has_one_cli_executable(self):
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        spec_path = os.path.join(project_root, "ecc.spec")

        with open(spec_path, encoding="utf-8") as f:
            source = f.read()

        assert source.count(" = Analysis(") == 1
        assert "ecc-agent-rpc" not in source

    def test_pyinstaller_spec_collects_doc_guides(self):
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        spec_path = os.path.join(project_root, "ecc.spec")

        with open(spec_path, encoding="utf-8") as f:
            source = f.read()

        assert "datas.extend(collect_doc_guides())" in source
        assert '"chipcompiler/docs/examples/gcd"' in source
        for stem in ("config-ref", "user-guide", "tutorial"):
            for lang in ("en", "cn"):
                assert f"chipcompiler/docs/ecc-{stem}.{lang}.md" in source

    def test_pyinstaller_spec_collects_rich_unicode_data_modules(self):
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        spec_path = os.path.join(project_root, "ecc.spec")

        with open(spec_path, encoding="utf-8") as f:
            source = f.read()

        assert "hiddenimports.extend(rich_unicode_data_hiddenimports())" in source
