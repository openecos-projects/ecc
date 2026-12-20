"""Project declarations and clock material for flow policy."""

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chipcompiler.rtl2gds import NoClockDecision


@dataclass
class ProjectConfig:
    design_name: str = ""
    design_top: str = ""
    design_rtl: list[str] = field(default_factory=list)
    design_netlist: str = ""
    design_golden_netlist: str = ""
    design_def: str = ""
    design_sdc: str = ""
    design_spef: str = ""
    design_clock_port: str = ""
    design_frequency_mhz: float = 0.0

    pdk_name: str = ""
    pdk_root: str = ""
    pdk_overrides: dict[str, object] = field(default_factory=dict)

    flow_preset: str = ""
    # Declared [flow] skip_steps spelling; None when the key is absent (the
    # code default then applies). An explicit declaration wins over the
    # manifest's per-workspace value, like every other key.
    flow_skip_steps: list[str] | None = None
    # Raw declared [flow] no_clock value. Presence in _explicit_keys
    # distinguishes explicit false from an absent flag; the canonical resolver
    # rejects non-Boolean declarations instead of coercing them.
    flow_no_clock: object = False
    # Raw declared [flow] klayout_signoff value; presence in _explicit_keys
    # distinguishes an explicit false from the absent (off) flag.
    flow_klayout_signoff: object = False
    # Declared [flow] lec_engine spelling; None when the key is absent (the
    # code default engine then applies).
    flow_lec_engine: str | None = None
    # Declared [flow] insert_steps spelling (``["lec@cts"]``); None when the
    # key is absent (nothing is inserted).
    flow_insert_steps: list[str] | None = None
    # Declared [flow] max_parallel_steps; None when the key is absent (the code
    # default then applies). A run-time knob only: it is never stored in the
    # workspace and does not take part in flow selection.
    flow_max_parallel_steps: int | None = None
    config_path: str = ""
    project_dir: str = ""

    params_overrides: dict[str, object] = field(default_factory=dict)

    # Manifest-backed layer (project.json projects): the manifest's origin DEF.
    manifest_origin_def: str = ""
    # True when this config was assembled from the manifest alone (no
    # ecc.toml): the workspace's own [flow] is then the run target source.
    manifest_driven: bool = False

    # Winning skip_steps layer recorded by effective-config resolution
    # ("project.json" / "ecc.toml"); None when never resolved.
    _skip_steps_source: str | None = field(default=None, init=False, repr=False)
    _toml_error: str | None = field(default=None, init=False, repr=False)
    _declaration_errors: list[str] = field(default_factory=list, init=False, repr=False)
    _field_type_errors: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _param_errors: list[str] = field(default_factory=list, init=False, repr=False)
    _timing_input_error: str | None = field(default=None, init=False, repr=False)
    # Raw design.clock_port material. The display/parameter field remains a
    # string for legacy callers, while inference must reject a declared list,
    # number or table rather than silently turning it into an empty clock.
    # None means a programmatically assembled config: use design_clock_port.
    _clock_material: object = field(default=None, init=False, repr=False)
    _pdk_config_errors: list[str] = field(default_factory=list, init=False, repr=False)
    _flow_config_errors: list[str] = field(default_factory=list, init=False, repr=False)
    # Parse provenance: dotted "<section>.<key>" names of every design/pdk/
    # flow key present in ecc.toml. An absent key may fill from a lower
    # (manifest) layer; an explicit value — even an empty/invalid one —
    # stays explicit and faces validation.
    _explicit_keys: frozenset = field(default_factory=frozenset, init=False, repr=False)


@dataclass(frozen=True)
class ProjectNoClockDecisionResolver:
    """Adapt project configuration to the canonical no-clock resolver."""

    config: ProjectConfig | None

    @property
    def declared(self) -> bool:
        return self.config is not None and "flow.no_clock" in self.config._explicit_keys

    def flow_config(self) -> dict[str, object]:
        if not self.declared:
            return {}
        assert self.config is not None
        return {"no_clock": self.config.flow_no_clock}

    def materials(self) -> dict[str, object] | None:
        if self.config is None:
            return None
        clock = getattr(self.config, "_clock_material", None)
        if clock is None:
            clock = getattr(self.config, "design_clock_port", None)
        return {"clock_port": clock}

    def resolve(self) -> "NoClockDecision":
        from chipcompiler.rtl2gds import resolve_no_clock

        return resolve_no_clock(self.flow_config(), materials=self.materials())


def _resolve_path(project_dir: str, path: str) -> str:
    path = os.path.expandvars(os.path.expanduser(path))
    if os.path.isabs(path):
        return path
    return os.path.join(project_dir, path)
