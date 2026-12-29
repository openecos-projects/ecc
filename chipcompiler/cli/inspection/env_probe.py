"""Host environment probes for `ecc doctor` and `ecc run` preflight.

Each probe returns a :class:`ProbeResult` describing one component's
availability. Probes never raise and never mutate process state; diagnostics
they trigger (tool logs, PDK validation errors) go to stderr so stdout stays
reserved for command records.
"""

import contextlib
import dataclasses
import importlib.util
import os
import pathlib
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chipcompiler.data.pdk.profiles import ProfileReport

PASS = "pass"
FAIL = "fail"
SKIP = "skip"


@dataclasses.dataclass(frozen=True)
class ProbeResult:
    component: str
    status: str
    required: bool = True
    detail: str = ""
    remediation: str = ""
    installed_at: str = ""
    pdk_profile: "ProfileReport | None" = None


def installed_at_for_path(path: str | os.PathLike[str] | None) -> str:
    """Return a best-effort UTC install timestamp for a resolved path.

    Python exposes no portable birth time on Linux, so use ctime (inode
    metadata change time). For a freshly extracted or copied install tree this
    matches the install time; later chmod/chown operations can change it. An
    unavailable path yields an empty string rather than failing the probe.
    """
    if not path:
        return ""
    try:
        timestamp = pathlib.Path(path).stat().st_ctime
    except OSError:
        return ""
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="seconds")


def _resolved_command_path(command: list[str]) -> str:
    if not command:
        return ""
    executable = command[0]
    if os.path.sep in executable or (os.altsep and os.altsep in executable):
        return executable
    return shutil.which(executable) or ""


def _installed_at_for_command(command: list[str]) -> str:
    return installed_at_for_path(_resolved_command_path(command))


def _installed_at_for_module(module_name: str) -> str:
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ValueError):
        return ""
    if spec is None or not spec.origin or not spec.has_location:
        return ""
    return installed_at_for_path(pathlib.Path(spec.origin).resolve().parent)


def probe_yosys() -> ProbeResult:
    from chipcompiler.tools.yosys.utility import (
        check_yosys_version,
        get_yosys_command,
        get_yosys_not_found_error,
        get_yosys_runtime,
    )

    command = get_yosys_command()
    if not command:
        return ProbeResult("yosys", FAIL, remediation=get_yosys_not_found_error())
    yosys_cmd, yosys_env = get_yosys_runtime()
    version_ok, version_str, version_error = check_yosys_version(yosys_cmd, yosys_env)
    detail = f"{' '.join(command)} ({version_str})" if version_str else " ".join(command)
    installed_at = _installed_at_for_command(command)
    if version_ok:
        return ProbeResult("yosys", PASS, detail=detail, installed_at=installed_at)
    return ProbeResult(
        "yosys",
        FAIL,
        detail=detail,
        remediation=version_error,
        installed_at=installed_at,
    )


def probe_yosys_slang() -> ProbeResult:
    """Doctor-only probe: spawn yosys and check the slang frontend."""
    from chipcompiler.tools.yosys.utility import (
        check_slang_support,
        get_yosys_command,
        get_yosys_runtime,
    )

    command = get_yosys_command()
    if not command:
        return ProbeResult("yosys-slang", SKIP, detail="yosys not installed")
    yosys_cmd, yosys_env = get_yosys_runtime()
    with (
        tempfile.TemporaryDirectory() as probe_dir,
        tempfile.TemporaryFile("w+") as log_file,
        contextlib.redirect_stdout(sys.stderr),
    ):
        supported = check_slang_support(yosys_cmd, probe_dir, yosys_env, log_file)
    if supported:
        return ProbeResult(
            "yosys-slang",
            PASS,
            detail="read_slang frontend available",
            installed_at=_installed_at_for_command(command),
        )
    return ProbeResult(
        "yosys-slang",
        FAIL,
        remediation=(
            "Use a yosys build with slang support (builtin since v0.67, or a loadable "
            "slang plugin), e.g. the latest OSS CAD Suite."
        ),
        installed_at=_installed_at_for_command(command),
    )


def probe_ecc_tools() -> ProbeResult:
    from chipcompiler.cli.core.version_info import distribution_version
    from chipcompiler.tools.ecc.utility import is_eda_exist

    version = distribution_version("ecc-tools-bin")
    if is_eda_exist():
        return ProbeResult(
            "ecc-tools",
            PASS,
            detail=f"ecc-tools-bin {version}",
            installed_at=_installed_at_for_module("ecc_tools_bin"),
        )
    return ProbeResult(
        "ecc-tools",
        FAIL,
        remediation="Reinstall the ecc CLI bundle; the bundled ecc-tools-bin package is missing.",
    )


def probe_dreamplace() -> ProbeResult:
    from chipcompiler.cli.core.version_info import distribution_version
    from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist

    version = distribution_version("ecc-dreamplace")
    with contextlib.redirect_stdout(sys.stderr):
        available = is_eda_exist()
    if available:
        return ProbeResult(
            "dreamplace",
            PASS,
            detail=f"ecc-dreamplace {version}",
            installed_at=_installed_at_for_module("dreamplace"),
        )
    return ProbeResult(
        "dreamplace",
        FAIL,
        remediation="Reinstall the ecc CLI bundle; the bundled ecc-dreamplace package is missing.",
    )


def probe_klayout() -> ProbeResult:
    from chipcompiler.tools.klayout_tool.utility import is_eda_exist

    if is_eda_exist():
        return ProbeResult(
            "klayout",
            PASS,
            required=False,
            detail="klayout module available",
            installed_at=_installed_at_for_module("klayout"),
        )
    return ProbeResult(
        "klayout",
        FAIL,
        required=False,
        detail="optional; Python module for flow thumbnails; gdsview also needs the GUI executable",
        remediation="pip install klayout and install the KLayout GUI executable",
    )


def probe_klayout_cli() -> ProbeResult:
    """The KLayout batch executable the post-harden signoff steps run."""
    from chipcompiler.tools.klayout_tool.cli import resolve_klayout_bin_or_none

    klayout_bin = resolve_klayout_bin_or_none()
    if klayout_bin is not None:
        return ProbeResult("klayout-cli", PASS, required=False, detail=str(klayout_bin))
    return ProbeResult(
        "klayout-cli",
        FAIL,
        required=False,
        detail="needed by the post-harden steps of flow.klayout_signoff",
        remediation="Install KLayout on PATH or set KLAYOUT_BIN to the klayout executable.",
    )


def probe_sizer() -> ProbeResult:
    from chipcompiler.tools.ecc_sizer.utility import (
        get_sizer_command,
        is_eda_exist,
        is_sizer_runtime_exist,
    )

    command = get_sizer_command()
    if is_eda_exist() and is_sizer_runtime_exist():
        return ProbeResult(
            "sizer",
            PASS,
            detail=" ".join(command),
            installed_at=_installed_at_for_command(command),
        )
    return ProbeResult(
        "sizer",
        FAIL,
        detail="required by timing optimization steps",
        remediation=(
            "Build ecc-sizer, add its build/src directory to PATH, and set "
            "CHIPCOMPILER_ECC_SIZER_ROOT to the checkout."
        ),
        installed_at=_installed_at_for_command(command),
    )


def probe_ecc_placeopt() -> ProbeResult:
    from chipcompiler.tools.ecc_placeopt.utility import (
        get_placeopt_command,
        get_placeopt_not_found_error,
        get_placeopt_runtime,
        query_placeopt_version,
    )

    command = get_placeopt_command()
    if not command:
        return ProbeResult(
            "ecc-placeopt",
            FAIL,
            detail="required by placement, legalization, and timing optimization steps",
            remediation=get_placeopt_not_found_error(),
        )
    runtime_cmd, runtime_env = get_placeopt_runtime()
    ver = query_placeopt_version(runtime_cmd, runtime_env)
    installed_at = _installed_at_for_command(command)
    if ver is None:
        return ProbeResult(
            "ecc-placeopt",
            FAIL,
            detail=" ".join(command),
            remediation="ecc-placeopt --version failed; verify the binary and runtime libraries.",
            installed_at=installed_at,
        )
    cuda_suffix = f", CUDA={ver.cuda}" if ver.cuda else ""
    detail = f"{' '.join(command)} (v{ver.version}{cuda_suffix})"
    return ProbeResult(
        "ecc-placeopt",
        PASS,
        detail=detail,
        installed_at=installed_at,
    )


def probe_kepler_formal() -> ProbeResult:
    from chipcompiler.tools.kepler_formal.utility import (
        get_kepler_formal_command,
        get_kepler_formal_not_found_error,
    )

    command = get_kepler_formal_command()
    if command:
        return ProbeResult(
            "kepler-formal",
            PASS,
            detail=" ".join(command),
            installed_at=_installed_at_for_command(command),
        )
    return ProbeResult("kepler-formal", FAIL, remediation=get_kepler_formal_not_found_error())


def probe_pdk(cfg) -> ProbeResult:
    from chipcompiler.cli.project.config import (
        _validate_pdk_contents,
        infer_pdk_name,
        resolve_env_pdk_root,
        resolve_pdk_overrides,
        resolve_pdk_root,
    )

    if cfg is None:
        root, _env_var = resolve_env_pdk_root(require_dir=False)
        if not root:
            return ProbeResult(
                "pdk",
                SKIP,
                detail=(
                    "no ecc.toml found; run inside a project, pass --project, or export "
                    "ECC_PDK_ROOT or CHIPCOMPILER_ICS55_PDK_ROOT"
                ),
            )
    else:
        root = resolve_pdk_root(cfg)
        if not root:
            return ProbeResult(
                "pdk",
                FAIL,
                detail=f"pdk.name={cfg.pdk_name}",
                remediation=(
                    "Set pdk.root in ecc.toml, or export ECC_PDK_ROOT "
                    "pointing at the installed PDK."
                ),
            )

    with contextlib.redirect_stdout(sys.stderr):
        pdk_name = infer_pdk_name(root) if cfg is None else cfg.pdk_name
        problem = _validate_pdk_contents(
            pdk_name,
            root,
            resolve_pdk_overrides(cfg) if cfg is not None else None,
        )
        from chipcompiler.data.pdk import get_pdk
        from chipcompiler.data.pdk.profiles import SCHEMA, inspect_profile
        from chipcompiler.utility import JsonReadError

        report = None
        if pdk_name == "ics55":
            try:
                views = get_pdk(
                    pdk_name,
                    root,
                    overrides=resolve_pdk_overrides(cfg) if cfg else {},
                    validate=False,
                )
                if views.config_variant == SCHEMA:
                    report = inspect_profile(
                        views,
                        "standard",
                        params=cfg.params_overrides if cfg else {},
                        require_rcx=cfg is None,
                    )
                    problem = problem or report.problem
            except (JsonReadError, OSError, ValueError) as exc:
                problem = str(exc)
        if problem is None and cfg is not None:
            from chipcompiler.cli.project.readiness import pdk_problem_for_project

            problem = pdk_problem_for_project(cfg)

    if problem is None:
        return ProbeResult("pdk", PASS, detail=root, installed_at=installed_at_for_path(root))
    if cfg is None:
        if pdk_name == "ics55":
            problem += (
                "\nPoint ECC_PDK_ROOT or CHIPCOMPILER_ICS55_PDK_ROOT at an installed ICS55 PDK."
            )
            if "PDK has no liberty files" in problem:
                problem += " Run `make unzip` in the PDK directory to extract the Liberty files."
        else:
            problem += f"\nPoint ECC_PDK_ROOT at an installed {pdk_name.upper()} PDK."
    return ProbeResult(
        "pdk",
        FAIL,
        detail=root,
        remediation=problem,
        pdk_profile=report,
        installed_at=installed_at_for_path(root),
    )


_PROBES = {
    "yosys": probe_yosys,
    "yosys-slang": probe_yosys_slang,
    "ecc-tools": probe_ecc_tools,
    "dreamplace": probe_dreamplace,
    "klayout": probe_klayout,
    "klayout-cli": probe_klayout_cli,
    "sizer": probe_sizer,
    "ecc-placeopt": probe_ecc_placeopt,
    "kepler-formal": probe_kepler_formal,
}

ALL_COMPONENTS = (*_PROBES, "pdk")


def probe_environment(components, *, cfg=None, include_slang=True) -> list[ProbeResult]:
    """Run the requested probes in order and return their results.

    A probe that raises is reported as a failure instead of aborting the
    sweep: doctor's job is to describe the environment, not to crash on it.
    """
    results = []
    for component in components:
        if component == "yosys-slang" and not include_slang:
            continue
        try:
            if component == "pdk":
                results.append(probe_pdk(cfg))
            else:
                results.append(_PROBES[component]())
        except Exception as exc:  # noqa: BLE001 -- probes must not crash doctor
            results.append(ProbeResult(component, FAIL, remediation=f"probe failed: {exc}"))
    return results


# Runtime component each step-tool identifier requires. Tools missing from
# the mapping need no host component.
_TOOL_COMPONENTS = {
    "ecc": "ecc-tools",
    "yosys": "yosys",
    "kepler_formal": "kepler-formal",
    "dreamplace": "dreamplace",
    "sizer": "sizer",
    "placeopt": "ecc-placeopt",
    "klayout": "klayout-cli",
}


def probe_components_for_preset(
    preset: str,
    *,
    skip: tuple[str, ...] = (),
    lec_engine=None,
    insert: tuple[str, ...] = (),
    klayout_signoff: bool = False,
) -> tuple[str, ...]:
    """Components a flow preset needs at minimum before it can start.

    The PDK is not probed here: `ecc run` already validates it through
    validate_project_config, and the slang check is left to the synthesis
    step's existing fail-fast so preflight stays fast. Skipped steps are
    filtered out first, so their tools are never probed; inserted steps are
    added, so an inserted LEC probes the LEC engine even when post_route_lec
    is skipped.
    """
    from chipcompiler import rtl2gds as rtl2gds_api
    from chipcompiler.data.types import DEFAULT_LEC_ENGINE

    engine = DEFAULT_LEC_ENGINE if lec_engine is None else lec_engine
    preset_steps = rtl2gds_api.preset_flow(preset, klayout_signoff=klayout_signoff)
    if preset_steps is None:
        raise KeyError(preset)
    steps = rtl2gds_api.substitute_lec_engine(preset_steps, engine)
    steps = rtl2gds_api.filter_flow_steps(steps, skip)
    steps = rtl2gds_api.insert_flow_steps(steps, insert, engine)
    return probe_components_for_steps(steps)


def probe_components_for_steps(steps) -> tuple[str, ...]:
    """Components a concrete (step, tool, state) chain needs before it can start.

    Derived from the explicit tool-to-runtime mapping, so a Yosys-only
    range preflights Yosys and an ECC-only range preflights ecc-tools —
    each exactly once, in stable order.
    """
    tools = {tool for _step, tool, _state in steps}
    mapped = {_TOOL_COMPONENTS.get(tool) for tool in tools}
    return tuple(
        component
        for component in (
            "ecc-tools",
            "yosys",
            "dreamplace",
            "sizer",
            "ecc-placeopt",
            "kepler-formal",
            "klayout-cli",
        )
        if component in mapped
    )


def static_probe(component: str) -> ProbeResult:
    """Discover host components without importing native runtimes or executing tools."""
    if component == "yosys":
        from chipcompiler.tools.yosys.utility import get_yosys_command

        available = bool(get_yosys_command())
    elif component in {"dreamplace", "ecc-tools"}:
        module = "dreamplace" if component == "dreamplace" else "ecc_tools_bin"
        available = importlib.util.find_spec(module) is not None
    else:
        return _PROBES[component]()
    return ProbeResult(
        component,
        PASS if available else FAIL,
        remediation="" if available else f"Install {component}.",
    )
