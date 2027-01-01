"""Whether a step has the design data it requires before its tool runs.

A required design state must be carried by the design the step reads, as its
design source's response publishes it. Required analysis data must be
published by the successful response of the upstream step the request names
or, when no step provides it, come from a project declaration.
"""

from pathlib import Path

from chipcompiler.data.flow.plan import entry_design_states
from chipcompiler.data.handshake.messages import ParasiticsSource as ParasiticsSource
from chipcompiler.data.handshake.messages import StepRequest, UpstreamResponse
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import (
    AnalysisData,
    DesignData,
    DesignState,
    StepEnum,
    flow_step_policy,
)
from chipcompiler.data.workspace.layout import WorkspaceStepBase as WorkspaceStep

from .handshake import (
    link_requires_committed_verification,
    load_verified_response,
    resolve_verified_upstream_artifact,
    resolve_verified_upstream_directory,
)
from .request import retained_provider_link


def missing_design_data(
    request: StepRequest, step: WorkspaceStep, *, declared_spef: Path | None
) -> frozenset[DesignData]:
    """Required design data the step has neither from upstream nor declared.

    Design states must be carried by the design the step reads. Analysis data
    must be available as :func:`analysis_available` decides.
    """
    input_states = input_design_states(request)
    missing: set[DesignData] = set()
    for item in flow_step_policy(request.step, tool=request.tool).requires:
        if isinstance(item, DesignState):
            if item not in input_states:
                missing.add(item)
            elif item in request.upstream:
                link = request.upstream[item]
                if link_requires_committed_verification(request.workspace_directory, link):
                    if not link.attempt_id:
                        missing.add(item)
                    else:
                        rsp = load_verified_response(
                            request.workspace_directory / link.step_directory,
                            expected_attempt_id=link.attempt_id,
                            expected_manifest_sha256=link.manifest_sha256,
                            require_success=True,
                            require_committed=True,
                        )
                        if rsp is None or item not in rsp.design_states:
                            missing.add(item)
        elif not analysis_available(request, item, step, declared_spef=declared_spef):
            missing.add(item)
    return frozenset(missing)


def analysis_available(
    request: StepRequest, item: AnalysisData, step: WorkspaceStep, *, declared_spef: Path | None
) -> bool:
    """Whether the step has *item*.

    An upstream step the request names supplies it only through its successful
    response for the accepted run. Without one, parasitics and power fall back
    as :func:`parasitics_source` and :func:`power_source` resolve them, and the
    golden netlist comes from the step's own golden input.
    """
    match item:
        case AnalysisData.PARASITICS:
            return parasitics_source(request, declared_spef=declared_spef) is not None
        case AnalysisData.POWER:
            return power_source(request) is not None
        case AnalysisData.GOLDEN_NETLIST:
            if item in request.upstream:
                return published_upstream(request, item)
            return getattr(step.input, "golden_verilog", None) is not None


def _committed_golden(request: StepRequest, link: UpstreamResponse) -> Path | None:
    """Check the selected netlist even when its producer publishes only physical outputs."""
    path = request.inputs.golden_verilog
    if not link.attempt_id or path is None:
        return None
    root = request.workspace_directory
    directory = root / link.step_directory
    # Workers have already pinned the path. Preflight sees the mirror name.
    generation = directory / ".generations" / link.attempt_id
    if path.is_relative_to(generation):
        path = directory / path.relative_to(generation)
    if not path.is_relative_to(directory / "output"):
        return None
    return resolve_verified_upstream_artifact(root, link, path)


def parasitics_source(
    request: StepRequest, *, declared_spef: Path | None
) -> ParasiticsSource | None:
    """Where the step reads parasitics, or None when it has none.

    An upstream RCX step the request names supplies them only through its
    successful response for the accepted run. Without one, the step reads the
    project's declared SPEF, else the RCX outputs a derived workspace
    inherited from its source.
    """
    from chipcompiler.data.artifacts.spef import find_spef_files

    link = request.upstream.get(AnalysisData.PARASITICS)
    if link is None:
        if declared_spef is not None:
            return ParasiticsSource(None)
        inherited = StepDirectories.at(request.workspace_directory).path(StepEnum.RCX.value)
        link = retained_provider_link(inherited, StepEnum.RCX.value)
        if link is None:
            return (
                ParasiticsSource(inherited / "output")
                if find_spef_files(inherited / "output")
                else None
            )
    if not link.attempt_id:
        return None
    accepted = _accepted_outputs(request, AnalysisData.PARASITICS, link)
    if not accepted:
        return None
    if link_requires_committed_verification(request.workspace_directory, link):
        resolved_spefs: list[Path] = []
        for spef_path in accepted:
            verified = resolve_verified_upstream_artifact(
                request.workspace_directory,
                link,
                spef_path,
                require_success=True,
            )
            if verified is None:
                return None
            resolved_spefs.append(verified)
        gen_output_dir = resolved_spefs[0].parent
        try:
            find_spef_files(gen_output_dir, accepted=tuple(resolved_spefs))
        except ValueError:
            return None
        return ParasiticsSource(gen_output_dir, tuple(resolved_spefs))
    root = request.workspace_directory / link.step_directory
    try:
        find_spef_files(root / "output", accepted=accepted)
    except ValueError:
        return None
    return ParasiticsSource(root / "output", accepted)


def power_source(request: StepRequest) -> Path | None:
    """Resolve the exact accepted power dataset, or an inherited workspace product."""
    from chipcompiler.data.artifacts.power import resolve_power_dataset

    link = request.upstream.get(AnalysisData.POWER)
    if link is None:
        inherited = StepDirectories.at(request.workspace_directory).path(
            StepEnum.POWER_ANALYSIS.value
        )
        link = retained_provider_link(inherited, StepEnum.POWER_ANALYSIS.value)
        if link is None:
            path = resolve_power_dataset(inherited)
            return path if path.is_file() else None
    if not link.attempt_id:
        return None
    paths = _accepted_outputs(request, AnalysisData.POWER, link)
    if len(paths) != 1:
        return None
    step_dir = request.workspace_directory / link.step_directory
    accepted = paths[0]
    if link_requires_committed_verification(request.workspace_directory, link):
        # R13-05: Committed power links MUST resolve a manifest-verified immutable artifact
        # inside the committed generation and NEVER fall back to mutable step outputs.
        return resolve_verified_upstream_artifact(
            request.workspace_directory,
            link,
            accepted,
            require_success=True,
        )
    resolved = resolve_verified_upstream_directory(
        request.workspace_directory,
        link,
        require_success=True,
    )
    if resolved is None:
        return None
    gen_dir, _rsp = resolved
    if gen_dir != step_dir:
        try:
            rel = accepted.relative_to(step_dir)
        except ValueError:
            rel = None
        if rel is not None and (gen_dir / rel).is_file():
            accepted = gen_dir / rel
    return resolve_power_dataset(step_dir, accepted_path=accepted)


def _accepted_outputs(
    request: StepRequest, item: AnalysisData, link: UpstreamResponse | None
) -> tuple[Path, ...]:
    if link is None or not link.attempt_id:
        return ()
    require_committed = link_requires_committed_verification(request.workspace_directory, link)
    if item == AnalysisData.GOLDEN_NETLIST and require_committed:
        golden = _committed_golden(request, link)
        return (golden,) if golden else ()
    response = load_verified_response(
        request.workspace_directory / link.step_directory,
        expected_attempt_id=link.attempt_id,
        expected_manifest_sha256=link.manifest_sha256,
        require_success=True,
        require_committed=require_committed,
    )
    if response is None or response.attempt_id != link.attempt_id:
        return ()
    # Legacy physical producers declare their netlist as design data.
    netlist = response.design.verilog
    if item == AnalysisData.GOLDEN_NETLIST and netlist and netlist == request.inputs.golden_verilog:
        return (netlist,)
    return response.outputs.get(item, ())


def published_upstream(request: StepRequest, item: AnalysisData) -> bool:
    """Only the successful response for the accepted attempt may supply data."""
    return bool(_accepted_outputs(request, item, request.upstream.get(item)))


def input_design_states(request: StepRequest) -> frozenset[DesignState]:
    """The design states of the design the step read.

    They come from the response of the step that supplied the design; a source
    that has not answered for the accepted run carries none. A design declared
    by the project is trusted to carry every design state the step requires or
    uses and, as the flow plan assumes, every state the chain builds before
    the step.
    """
    source = request.design_source
    if source is not None:
        if not source.attempt_id:
            return frozenset()
        require_committed = link_requires_committed_verification(
            request.workspace_directory, source
        )
        response = load_verified_response(
            request.workspace_directory / source.step_directory,
            expected_attempt_id=source.attempt_id,
            expected_manifest_sha256=source.manifest_sha256,
            require_committed=require_committed,
        )
        if response is not None and response.attempt_id == source.attempt_id:
            return response.design_states
        return frozenset()
    policy = flow_step_policy(request.step, tool=request.tool)
    return entry_design_states(request.step) | frozenset(
        item for item in policy.requires | policy.uses if isinstance(item, DesignState)
    )
