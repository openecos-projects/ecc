"""A fresh process can validate a plugin ledger before activating the provider."""

import json
import os
import subprocess
import sys
from textwrap import dedent


def test_plugin_manifest_is_passive_until_dispatch(tmp_path):
    plugin = tmp_path / "sample_provider"
    plugin.mkdir()
    (plugin / "__init__.py").touch()
    (plugin / "builder.py").write_text("def build_step(): return 'built'\n")
    manifest = plugin / "tool.toml"
    manifest.write_text(
        "schema_version = 1\n"
        'tool_id = "sample"\n'
        'distribution = "plugin"\n'
        'ownership = "third_party"\n'
        'entry = "chipcompiler.tools.sample_provider.adapter:Adapter"\n'
    )
    step = {
        "name": "sample_action",
        "tool": "sample",
        "directory": "01_sample_action",
        "category": "pnr",
        "state": "Success",
    }
    ledger = tmp_path / "flow.json"
    ledger.write_text(json.dumps({"schema_version": 3, "steps": [step]}))
    script = dedent("""
        import json
        import sys
        from pathlib import Path
        from chipcompiler.data.flow.document import load_flow_document
        from chipcompiler.data.tool.config_reads import step_config_reads

        ledger = Path(sys.argv[1])
        assert load_flow_document(ledger) == json.loads(ledger.read_text())
        assert step_config_reads("routing", "ecc")
        assert "chipcompiler.tools" not in sys.modules

        from chipcompiler.tools.registry import load_builder
        assert load_builder("sample").build_step() == "built"
        """)
    subprocess.run(
        [sys.executable, "-c", script, str(ledger)],
        env={**os.environ, "ECOS_TOOL_PLUGIN_MANIFESTS": str(manifest)},
        check=True,
    )
