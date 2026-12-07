"""Expose each packaged numbered playbook as both a resource and a prompt."""

from importlib.resources import files

from ecc_agent.mcp.registry import PromptSpec, ResourceSpec


def load_playbooks() -> tuple[list[ResourceSpec], list[PromptSpec]]:
    resources = []
    prompts = []
    for path in sorted(files("ecc_agent.playbooks").iterdir(), key=lambda item: item.name):
        if not path.name.endswith(".md"):
            continue
        slug = path.name[3:-3]
        text = path.read_text(encoding="utf-8")
        title = text.splitlines()[0].removeprefix("# ")
        resources.append(ResourceSpec(f"ecc://playbooks/{slug}", title, text))
        prompts.append(PromptSpec(f"playbook_{slug}", title, text))
    return resources, prompts
