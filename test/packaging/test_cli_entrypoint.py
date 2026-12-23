import os

from chipcompiler.cli.core.docs import GUIDE_STEMS, guide_filename


class TestPackaging:
    def test_ecc_console_script_in_pyproject(self):
        import tomllib

        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        pyproject = os.path.join(project_root, "pyproject.toml")
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        assert data["project"]["scripts"]["ecc"] == "chipcompiler.cli.main:main"
        assert "ecc-mcp" not in data["project"]["scripts"]
        assert "ecc_agent" not in data["tool"]["uv"]["build-backend"]["module-name"]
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
        assert "ecc_agent" not in source
        assert "agent_hiddenimports" not in source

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
        assert '"docs/examples/gcd"' in source
        assert "docs/examples/gcd/gcd.v" in source
        assert "agent-guide" not in source
        for topic in GUIDE_STEMS:
            for lang in ("en", "cn"):
                assert f"docs/guides/{guide_filename(topic, lang)}" in source

    def test_pyinstaller_spec_collects_rich_unicode_data_modules(self):
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        spec_path = os.path.join(project_root, "ecc.spec")

        with open(spec_path, encoding="utf-8") as f:
            source = f.read()

        assert "hiddenimports.extend(rich_unicode_data_hiddenimports())" in source
