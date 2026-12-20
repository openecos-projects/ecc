"""The ``req.json`` and ``rsp.json`` files in a step directory.

The flow writes a step's request to ``req.json`` before the step runs; the
step's worker writes its response to ``rsp.json`` when it finishes. Steps
exchange data through these two files rather than through the shared flow
ledger. Both are validated strictly on read and replaced atomically on write.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final, cast

from chipcompiler.data.handshake.messages import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
)
from chipcompiler.data.step import is_step_directory_name
from chipcompiler.data.step.generation_verify import (
    read_generation_head,
    read_verified_artifact_bytes,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)
from chipcompiler.data.types import AnalysisData, DesignData, DesignState, flow_step_policy
from chipcompiler.diagnostics.core.model import StructuredStepError, WorkspaceError
from chipcompiler.utility.file import write_text_atomic

REQ_FILE: Final = "req.json"
RSP_FILE: Final = "rsp.json"
SCHEMA_VERSION: Final = 1


class HandshakeError(ValueError):
    """A ``req.json`` or ``rsp.json`` that cannot be trusted."""


def write_request(request: StepRequest) -> Path:
    path = request.directory / REQ_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, _dumps(_request_json(request)))
    return path


def load_request(step_directory: Path) -> StepRequest:
    """The request in *step_directory*; a missing or invalid file raises."""
    data = _load(step_directory / REQ_FILE)
    if data is None:
        raise HandshakeError(f"{step_directory / REQ_FILE} is missing")
    return _request_from_json(data)


def serialize_response(response: StepResponse) -> str:
    """Serialize *response* to its canonical JSON text representation."""
    return _dumps(_response_json(response))


def write_response(step_directory: Path, response: StepResponse) -> Path:
    path = step_directory / RSP_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, serialize_response(response))
    return path


def load_response(step_directory: Path) -> StepResponse | None:
    """The response in *step_directory*; None before the step has answered."""
    data = _load(step_directory / RSP_FILE)
    return None if data is None else _response_from_json(data)


def _load_verified_generation_response(
    step_directory: Path,
    *,
    expected_attempt_id: str | None = None,
    expected_manifest_sha256: str | None = None,
    expected_step: str | None = None,
) -> tuple[bool, StepResponse | None]:
    """Load ``rsp.json`` from the step's verified committed Generation via ONE ``O_NOFOLLOW`` FD.

    Returns ``(has_head, verified_response)``. When a Generation Head exists on disk (or is
    corrupt/inconsistent, or lacks a manifest ``rsp.json`` entry), returns ``(True, None)`` so
    callers fail closed instead of falling back to an unverified mutable mirror (R10-03).
    """
    try:
        head = read_generation_head(step_directory, expected_step_id=expected_step)
    except WorkspaceError:
        return (True, None)
    if head is None:
        return (False, None)
    if expected_attempt_id is not None and head.active_generation_id != expected_attempt_id:
        return (True, None)
    if expected_manifest_sha256 is not None and head.manifest_sha256 != expected_manifest_sha256:
        return (True, None)

    try:
        gen_dir, manifest = verify_generation_head_and_manifest(
            step_directory,
            head,
            expected_step_id=expected_step,
        )
    except WorkspaceError:
        return (True, None)

    rsp_entry = next(
        (item for item in manifest.files if item.relative_path == RSP_FILE),
        None,
    )
    if rsp_entry is None:
        return (True, None)

    try:
        rsp_path, rsp_bytes = read_verified_artifact_bytes(
            gen_dir, head.active_generation_id, rsp_entry
        )
        parsed = json.loads(rsp_bytes.decode("utf-8"))
        table = _table(parsed, str(rsp_path))
        if table.get("schema_version") != SCHEMA_VERSION:
            return (True, None)
        response = _response_from_json(table)
    except (WorkspaceError, OSError, UnicodeDecodeError, ValueError, HandshakeError):
        return (True, None)
    if response.attempt_id != head.active_generation_id:
        return (True, None)
    if response.step != head.step_id:
        return (True, None)
    if expected_step is not None and response.step != expected_step:
        return (True, None)
    return (True, response)


def load_verified_response(
    step_directory: Path,
    *,
    expected_attempt_id: str | None = None,
    expected_manifest_sha256: str | None = None,
    expected_step: str | None = None,
    require_success: bool = False,
    require_committed: bool = False,
) -> StepResponse | None:
    """Resolve a step's response, preferring verified immutable Generation storage (R8-03 / F03).

    When a Generation Head exists or ``require_committed=True``, requires a cryptographically
    verified Head, manifest, manifest ``rsp.json`` entry, matching attempt ID, step identity,
    and digest — never falling back to the mutable mirror file.
    """
    has_head, gen_response = _load_verified_generation_response(
        step_directory,
        expected_attempt_id=expected_attempt_id,
        expected_manifest_sha256=expected_manifest_sha256,
        expected_step=expected_step,
    )
    if gen_response is not None:
        if require_success and gen_response.status is not ResponseStatus.SUCCESS:
            return None
        return gen_response
    if require_committed or has_head:
        return None

    try:
        mirror_rsp = load_response(step_directory)
    except (HandshakeError, OSError, UnicodeDecodeError):
        return None
    if mirror_rsp is None:
        return None
    if expected_attempt_id is not None and mirror_rsp.attempt_id != expected_attempt_id:
        return None
    if expected_step is not None and mirror_rsp.step != expected_step:
        return None
    if require_success and mirror_rsp.status is not ResponseStatus.SUCCESS:
        return None
    return mirror_rsp


def link_requires_committed_verification(workspace_directory: Path, link: UpstreamResponse) -> bool:
    """Whether *link* requires immutable Generation Head/manifest/response checks (R13-04)."""
    if link.require_committed or link.manifest_sha256 is not None:
        return True
    step_directory = workspace_directory / link.step_directory
    gen_root = step_directory / ".generations"
    if gen_root.exists() or gen_root.is_symlink():
        return True
    try:
        return read_generation_head(step_directory) is not None
    except WorkspaceError:
        return True


def resolve_verified_upstream_directory(
    workspace_directory: Path,
    link: UpstreamResponse,
    *,
    expected_step: str | None = None,
    require_success: bool = True,
) -> tuple[Path, StepResponse] | None:
    """Verify *link* and return ``(artifact_root, response)`` bound to the verified generation.

    Fails closed (``None``) whenever *link* is unanswered (``attempt_id`` is None/empty), or when
    a committed Generation Head/manifest/``rsp.json`` verification fails (R12-03 / R13-04).
    """
    if not link.attempt_id:
        return None
    step_directory = workspace_directory / link.step_directory
    try:
        head = read_generation_head(step_directory, expected_step_id=expected_step)
    except WorkspaceError:
        return None
    if head is not None:
        if head.active_generation_id != link.attempt_id:
            return None
        if link.manifest_sha256 is not None and head.manifest_sha256 != link.manifest_sha256:
            return None
        try:
            gen_dir, _manifest = verify_generation_head_and_manifest(
                step_directory,
                head,
                expected_step_id=expected_step,
            )
        except WorkspaceError:
            return None
        rsp = load_verified_response(
            step_directory,
            expected_attempt_id=link.attempt_id,
            expected_manifest_sha256=link.manifest_sha256,
            expected_step=expected_step,
            require_success=require_success,
            require_committed=True,
        )
        if rsp is None:
            return None
        return (gen_dir, rsp)
    if link_requires_committed_verification(workspace_directory, link):
        return None
    rsp = load_verified_response(
        step_directory,
        expected_attempt_id=link.attempt_id,
        expected_manifest_sha256=link.manifest_sha256,
        expected_step=expected_step,
        require_success=require_success,
        require_committed=False,
    )
    if rsp is None:
        return None
    return (step_directory, rsp)


def resolve_verified_upstream_artifact(
    workspace_directory: Path,
    link: UpstreamResponse,
    accepted_path: Path,
    *,
    expected_step: str | None = None,
    require_success: bool = True,
) -> Path | None:
    """Resolve *accepted_path* inside a committed upstream generation and verify its manifest entry.

    Fails closed (returns ``None``) if *link* is unanswered, Head/manifest/``rsp.json`` fails
    verification, *accepted_path* escapes the step directory, the relative path is missing from
    ``manifest.files``, or the immutable file on disk is missing/symlinked/corrupted (R13-05).
    """
    if not link.attempt_id:
        return None
    step_directory = workspace_directory / link.step_directory
    try:
        rel = accepted_path.relative_to(step_directory)
    except ValueError:
        return None
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        return None
    rel_posix = rel.as_posix()
    try:
        head = read_generation_head(step_directory, expected_step_id=expected_step)
    except WorkspaceError:
        return None
    if head is None:
        return None
    if head.active_generation_id != link.attempt_id:
        return None
    if link.manifest_sha256 is not None and head.manifest_sha256 != link.manifest_sha256:
        return None
    try:
        gen_dir, manifest = verify_generation_head_and_manifest(
            step_directory,
            head,
            expected_step_id=expected_step,
        )
    except WorkspaceError:
        return None
    rsp = load_verified_response(
        step_directory,
        expected_attempt_id=link.attempt_id,
        expected_manifest_sha256=link.manifest_sha256,
        expected_step=expected_step,
        require_success=require_success,
        require_committed=True,
    )
    if rsp is None:
        return None
    entry = next((item for item in manifest.files if item.relative_path == rel_posix), None)
    if entry is None:
        return None
    try:
        return verify_artifact_entry_file(gen_dir, head.active_generation_id, entry)
    except (WorkspaceError, OSError):
        return None


def clear_response(step_directory: Path) -> None:
    """Remove a previous response so a crashed run cannot leave it behind."""
    (step_directory / RSP_FILE).unlink(missing_ok=True)


# --- JSON shape -------------------------------------------------------------


def _dumps(data: dict[str, object]) -> str:
    return json.dumps(data, indent=2) + "\n"


def _load(path: Path) -> Mapping[str, object] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise HandshakeError(f"{path} is not valid UTF-8: {exc}") from None
    try:
        parsed: object = json.loads(text)
    except ValueError as exc:
        raise HandshakeError(f"{path} is not valid JSON: {exc}") from None
    data = _table(parsed, str(path))
    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        raise HandshakeError(f"{path} has unsupported schema_version {version!r}")
    return data


def _path_json(path: Path | None) -> str | None:
    return None if path is None else str(path)


def _design_json(design: DesignFiles) -> dict[str, object]:
    return {
        "def": _path_json(design.def_),
        "verilog": _path_json(design.verilog),
        "db": _path_json(design.db),
        "gds": _path_json(design.gds),
    }


def _link_json(source: UpstreamResponse) -> dict[str, object]:
    data: dict[str, object] = {
        "step_directory": source.step_directory,
        "attempt_id": source.attempt_id,
    }
    if source.manifest_sha256 is not None:
        data["manifest_sha256"] = source.manifest_sha256
    if source.require_committed:
        data["require_committed"] = True
    return data


def _optional_link_json(source: UpstreamResponse | None) -> dict[str, object] | None:
    return None if source is None else _link_json(source)


def _upstream_json(upstream: Mapping[DesignData, UpstreamResponse]) -> dict[str, object]:
    return {str(item): _link_json(source) for item, source in sorted(upstream.items())}


def _request_json(request: StepRequest) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_directory": str(request.workspace_directory),
        "step": request.step,
        "tool": request.tool,
        "step_directory": request.step_directory,
        "attempt_id": request.attempt_id,
        "inputs": {
            "design": _design_json(request.inputs.design),
            "golden_verilog": _path_json(request.inputs.golden_verilog),
            "spef": [str(path) for path in request.inputs.spef],
        },
        "design_source": _optional_link_json(request.design_source),
        "upstream": _upstream_json(request.upstream),
        "final_step": request.final_step,
        "layout_image": request.layout_image,
    }


def _response_json(response: StepResponse) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "step": response.step,
        "tool": response.tool,
        "attempt_id": response.attempt_id,
        "status": str(response.status),
        "design": _design_json(response.design),
        "design_states": sorted(str(state) for state in response.design_states),
        "outputs": {
            str(item): [str(path) for path in paths]
            for item, paths in sorted(response.outputs.items())
        },
        "design_source": _optional_link_json(response.design_source),
        "upstream": _upstream_json(response.upstream),
        **({"substage": response.substage} if response.substage is not None else {}),
        **(
            {"structured_error": response.structured_error}
            if response.structured_error is not None
            else {}
        ),
        "warnings": sorted(str(item) for item in response.warnings),
    }


# --- strict readers ---------------------------------------------------------


def _field(data: Mapping[str, object], key: str) -> object:
    if key not in data:
        raise HandshakeError(f"missing field {key!r}")
    return data[key]


def _text(data: Mapping[str, object], key: str) -> str:
    value = _field(data, key)
    if not isinstance(value, str) or not value:
        raise HandshakeError(f"{key!r} must be a non-empty string")
    return value


def _flag(data: Mapping[str, object], key: str) -> bool:
    value = _field(data, key)
    if not isinstance(value, bool):
        raise HandshakeError(f"{key!r} must be true or false")
    return value


def _table(value: object, key: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise HandshakeError(f"{key!r} must be a JSON object")
    return cast("dict[str, object]", value)  # JSON object keys are always strings.


def _strings(value: object, key: str) -> list[str]:
    if not isinstance(value, list):
        raise HandshakeError(f"{key!r} must be a list of non-empty strings")
    items: list[str] = []
    for item in cast("list[object]", value):
        if not isinstance(item, str) or not item:
            raise HandshakeError(f"{key!r} must be a list of non-empty strings")
        items.append(item)
    return items


def _optional_path(data: Mapping[str, object], key: str) -> Path | None:
    value = _field(data, key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise HandshakeError(f"{key!r} must be a path or null")
    return Path(value)


def _step(data: Mapping[str, object]) -> str:
    step = _text(data, "step")
    raw_tool = data.get("tool")
    tool = raw_tool if isinstance(raw_tool, str) and raw_tool else None
    try:
        flow_step_policy(step, tool=tool)
    except ValueError as exc:
        raise HandshakeError(str(exc)) from None
    return step


def _step_directory(data: Mapping[str, object]) -> str:
    name = _text(data, "step_directory")
    if not is_step_directory_name(name):
        raise HandshakeError(f"'step_directory' must be a single directory name: {name!r}")
    return name


def _design_data(name: str) -> DesignData:
    try:
        return DesignState(name)
    except ValueError:
        pass
    try:
        return AnalysisData(name)
    except ValueError:
        raise HandshakeError(f"unknown design data {name!r}") from None


def _design_files(value: object) -> DesignFiles:
    data = _table(value, "design")
    return DesignFiles(
        def_=_optional_path(data, "def"),
        verilog=_optional_path(data, "verilog"),
        db=_optional_path(data, "db"),
        gds=_optional_path(data, "gds") if "gds" in data else None,
    )


def _link(value: object, key: str) -> UpstreamResponse:
    data = _table(value, key)
    attempt_id = _field(data, "attempt_id")
    if attempt_id is not None and (not isinstance(attempt_id, str) or not attempt_id):
        raise HandshakeError(f"'{key}.attempt_id' must be a non-empty string or null")
    raw_sha = data.get("manifest_sha256")
    manifest_sha256: str | None = None
    if raw_sha is not None:
        if not isinstance(raw_sha, str) or not raw_sha:
            raise HandshakeError(f"'{key}.manifest_sha256' must be a non-empty string or null")
        if attempt_id is None:
            raise HandshakeError(
                f"'{key}.manifest_sha256' cannot be set when '{key}.attempt_id' is null"
            )
        manifest_sha256 = raw_sha
    raw_req = data.get("require_committed", False)
    if not isinstance(raw_req, bool):
        raise HandshakeError(f"'{key}.require_committed' must be true or false")
    require_committed = bool(raw_req or manifest_sha256 is not None)
    return UpstreamResponse(
        step_directory=_step_directory(data),
        attempt_id=attempt_id,
        manifest_sha256=manifest_sha256,
        require_committed=require_committed,
    )


def _optional_link(data: Mapping[str, object], key: str) -> UpstreamResponse | None:
    value = _field(data, key)
    return None if value is None else _link(value, key)


def _upstream(value: object) -> Mapping[DesignData, UpstreamResponse]:
    upstream = {
        _design_data(name): _link(source, f"upstream.{name}")
        for name, source in _table(value, "upstream").items()
    }
    return MappingProxyType(upstream)


def _request_from_json(data: Mapping[str, object]) -> StepRequest:
    workspace_directory = Path(_text(data, "workspace_directory"))
    if not workspace_directory.is_absolute():
        raise HandshakeError(f"'workspace_directory' must be absolute: {workspace_directory}")
    inputs = _table(_field(data, "inputs"), "inputs")
    return StepRequest(
        workspace_directory=workspace_directory,
        step=_step(data),
        tool=_text(data, "tool"),
        step_directory=_step_directory(data),
        attempt_id=_text(data, "attempt_id"),
        inputs=StepInputs(
            design=_design_files(_field(inputs, "design")),
            golden_verilog=_optional_path(inputs, "golden_verilog"),
            spef=tuple(Path(path) for path in _strings(_field(inputs, "spef"), "spef")),
        ),
        design_source=_optional_link(data, "design_source"),
        upstream=_upstream(_field(data, "upstream")),
        final_step=_flag(data, "final_step"),
        layout_image=_flag(data, "layout_image"),
    )


def _response_from_json(data: Mapping[str, object]) -> StepResponse:
    try:
        status = ResponseStatus(_text(data, "status"))
    except ValueError as exc:
        raise HandshakeError(f"invalid 'status': {exc}") from None
    states: set[DesignState] = set()
    for name in _strings(_field(data, "design_states"), "design_states"):
        state = _design_data(name)
        if not isinstance(state, DesignState):
            raise HandshakeError(f"{name!r} is analysis data, not a design state")
        states.add(state)
    outputs: dict[AnalysisData, tuple[Path, ...]] = {}
    for name, paths in _table(_field(data, "outputs"), "outputs").items():
        item = _design_data(name)
        if not isinstance(item, AnalysisData):
            raise HandshakeError(f"{name!r} is a design state, not analysis data")
        outputs[item] = tuple(Path(path) for path in _strings(paths, f"outputs.{name}"))
    structured_error = None
    if "structured_error" in data:
        try:
            structured_error = StructuredStepError.from_dict(
                _table(data["structured_error"], "structured_error")
            ).to_dict()
        except ValueError as exc:
            raise HandshakeError(str(exc)) from exc
    return StepResponse(
        structured_error=structured_error,
        substage=_text(data, "substage") if "substage" in data else None,
        step=_step(data),
        tool=_text(data, "tool"),
        attempt_id=_text(data, "attempt_id"),
        status=status,
        design=_design_files(_field(data, "design")),
        design_states=frozenset(states),
        outputs=MappingProxyType(outputs),
        design_source=_optional_link(data, "design_source"),
        upstream=_upstream(_field(data, "upstream")),
        warnings=frozenset(
            _design_data(name) for name in _strings(_field(data, "warnings"), "warnings")
        ),
    )
