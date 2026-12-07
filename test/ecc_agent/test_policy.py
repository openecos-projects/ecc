import json

import pytest

from ecc_agent.policy import (
    OutputBudgeter,
    PathGuard,
    PolicyTier,
    is_candidate_workspace,
    parse_policy,
)


def test_parse_policy():
    assert [parse_policy(raw) for raw in ("read-only", "candidate", "workspace-write")] == [
        PolicyTier.READ_ONLY,
        PolicyTier.CANDIDATE,
        PolicyTier.WORKSPACE_WRITE,
    ]
    with pytest.raises(ValueError, match="Unknown policy"):
        parse_policy("admin")


def test_path_guard(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "out").symlink_to(tmp_path, target_is_directory=True)
    guard = PathGuard(root)
    assert guard.resolve("missing/../future") == root / "future"
    for path in ("../secret", "out/secret", str(tmp_path / "secret"), "bad\0name"):
        with pytest.raises(ValueError):
            guard.resolve(path)


@pytest.mark.parametrize("name", ["../outside", "-x", "a/b", "z" * 65, "x\0y", ""])
def test_workspace_ids_reject_invalid_names(name):
    with pytest.raises(ValueError, match="Invalid workspace ID"):
        PathGuard.workspace_id(name)


def test_candidate_manifest_lineage_and_baseline(tmp_path):
    (tmp_path / "project.json").write_text(
        json.dumps(
            {
                "workspaces": [
                    {"workspace_id": "named", "tags": ["ai_candidate"]},
                    {
                        "workspace_id": "variant",
                        "source_workspace_id": "default",
                        "status": "success",
                    },
                    {
                        "workspace_id": "cand_baseline",
                        "source_workspace_id": "default",
                        "status": "baseline",
                    },
                ]
            }
        )
    )
    assert [
        is_candidate_workspace(name, tmp_path)
        for name in (
            "cand_new",
            "ecc_cand_new",
            "named",
            "variant",
            "cand_baseline",
            "default",
        )
    ] == [True, True, True, True, False, False]


def test_output_budget_counts_utf8_and_json_escaping():
    budget = OutputBudgeter(1024)
    assert json.loads(budget.encode({"value": "工艺"})) == {"value": "工艺"}
    data = {"value": '🧪\\\n"' * 5000}
    encoded = budget.encode(data)
    result = json.loads(encoded)
    assert len(encoded.encode("utf-8")) <= 1024
    assert result["truncated"] is True
    assert result["original_bytes"] > 1024
    assert result["max_bytes"] == 1024
    assert result["data"].startswith('{"value":')
    assert "�" not in result["data"]


def test_simulation_and_file_edit_policy_at_dispatch():
    from ecc_agent.mcp.registry import Registry
    from ecc_agent.tools.schema import CANONICAL_TOOLS

    specs = {spec.name: spec for spec in CANONICAL_TOOLS}
    bindings = [(specs[name], lambda args: args) for name in ("ecc_sim_run", "ecc_file_patch")]
    cases = [
        ("ecc_sim_run", {"action": "list"}, PolicyTier.READ_ONLY),
        ("ecc_sim_run", {"action": "detail", "simId": "sim"}, PolicyTier.READ_ONLY),
        ("ecc_sim_run", {"action": "run"}, PolicyTier.CANDIDATE),
        ("ecc_sim_run", {}, PolicyTier.CANDIDATE),
        ("ecc_file_patch", {"path": "rtl/a.v", "content": "test"}, PolicyTier.WORKSPACE_WRITE),
    ]
    for policy in PolicyTier:
        registry = Registry(bindings, [], [], policy, OutputBudgeter())
        assert [registry.call(name, args)["isError"] for name, args, _ in cases] == [
            policy < minimum for _, _, minimum in cases
        ]
