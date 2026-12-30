"""Atomic req/rsp publication and verification of immutable upstream responses."""

from pathlib import Path

from chipcompiler.data.handshake.codec import (
    REQ_FILE,
    RSP_FILE,
    HandshakeError,
    load_response,
    parse_response_bytes,
    serialize_request,
    serialize_response,
)
from chipcompiler.data.handshake.codec import SCHEMA_VERSION as SCHEMA_VERSION
from chipcompiler.data.handshake.codec import load_request as load_request
from chipcompiler.data.handshake.messages import (
    ResponseStatus,
    StepRequest,
    StepResponse,
    UpstreamResponse,
)
from chipcompiler.data.signoff.lineage import original_outputs, response_paths
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.artifacts.lineage import local_response
from chipcompiler.storage.generation.verify import (
    read_generation_head,
    read_verified_artifact_bytes,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)
from chipcompiler.utility.file import write_text_atomic


def write_request(request: StepRequest) -> Path:
    path = request.directory / REQ_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, serialize_request(request))
    return path


def write_response(step_directory: Path, response: StepResponse) -> Path:
    path = step_directory / RSP_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, serialize_response(response))
    return path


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
        response = parse_response_bytes(rsp_bytes, source=str(rsp_path))
    except (WorkspaceError, OSError, UnicodeDecodeError, ValueError, HandshakeError):
        return (True, None)
    if response.attempt_id != head.active_generation_id:
        return (True, None)
    if response.step != head.step_id:
        return (True, None)
    if expected_step is not None and response.step != expected_step:
        return (True, None)
    return (True, local_response(step_directory, head, response))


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


def verify_generation_outputs(
    step_directory: Path, name: str, link: UpstreamResponse, *, copy_to: Path | None = None
) -> None:
    """Verify the accepted outputs, optionally streaming them into a staged workspace."""
    head = read_generation_head(step_directory, expected_step_id=name)
    if (
        head is None
        or head.active_generation_id != link.attempt_id
        or head.manifest_sha256 != link.manifest_sha256
    ):
        raise ValueError(f"Cannot verify committed head for {name}")
    response = load_verified_response(
        step_directory,
        expected_step=name,
        expected_attempt_id=link.attempt_id,
        expected_manifest_sha256=link.manifest_sha256,
        require_success=True,
        require_committed=True,
    )
    if response is None or not original_outputs(response_paths(response), step_directory):
        raise ValueError(f"Cannot verify committed response for {name}")
    generation, manifest = verify_generation_head_and_manifest(step_directory, head)
    for entry in manifest.files:
        if not entry.relative_path.startswith("output/"):
            continue
        if copy_to is None:
            verify_artifact_entry_file(generation, head.active_generation_id, entry)
            continue
        destination = copy_to / entry.relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as sink:
            try:
                verify_artifact_entry_file(generation, head.active_generation_id, entry, sink=sink)
            except WorkspaceError:
                destination.unlink()
                raise
