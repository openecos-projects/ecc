import shlex

from chipcompiler.data.flow.status import (
    flow_step_status as flow_step_status,
)


def disclosure_cmd(command: str, project: str | None = None, workspace: str | None = None) -> str:
    parts = [command]
    if project:
        parts.append(f"--project {shlex.quote(project)}")
    if workspace is not None:
        parts.append(f"--workspace {shlex.quote(workspace)}")
    return " ".join(parts)
