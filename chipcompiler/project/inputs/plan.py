"""Project the input and output paths of a proposed step range."""

from dataclasses import fields
from pathlib import Path


def planned_input_facts(
    steps_by_name, selected: list[str], states: dict
) -> tuple[list[dict], list[dict]]:
    """Classify resolved inputs against earlier outputs of the selected execution plan."""
    step_facts = []
    missing = []
    producers = {}
    for name in selected:
        step = steps_by_name.get(name)
        inputs = {}
        if step is not None:
            for field in fields(step.input):
                if field.name == "db":
                    # The backend falls back to DEF/Verilog when its database is absent.
                    # LEC exposes its required golden input separately.
                    continue
                if field.name == "def_" and name == "pre_floorplan":
                    continue
                value = getattr(step.input, field.name)
                if value is None:
                    continue
                path = Path(value)
                input_name = "def" if field.name == "def_" else field.name
                exists = path.is_file()
                fact = {"path": str(path), "exists": exists}
                inputs[input_name] = fact
                if not exists:
                    producer = producers.get(str(path))
                    if producer:
                        fact["producer"] = producer
                        fact["producer_state"] = str(states.get(producer, "")).lower()
                    if not producer or fact["producer_state"] in {"success", "invalid"}:
                        missing.append({"step": name, "input": input_name, "path": str(path)})
            for path in _step_outputs(step):
                producers[path] = name
        step_facts.append(
            {
                "step": name,
                "tool": getattr(step, "tool", None),
                "inputs": inputs,
            }
        )

    return step_facts, missing


def output_paths(flow, executed: list[str]) -> dict[str, list[str]]:
    """Return existing and declared output paths for executed steps."""
    steps_by_name = {step.name: step for step in getattr(flow, "workspace_steps", ())}
    return {name: _step_outputs(steps_by_name.get(name)) for name in executed}


def _step_outputs(step) -> list[str]:
    paths = []
    if output := getattr(step, "output", None):
        for field in fields(output):
            value = getattr(output, field.name)
            values = value if isinstance(value, list) else [value]
            paths.extend(str(path) for path in values if path)
    return paths
