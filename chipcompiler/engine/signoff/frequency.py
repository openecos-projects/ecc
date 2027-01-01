"""Single-source STA frequency availability, value selection, and provenance."""

from collections.abc import Iterator
from dataclasses import dataclass

from chipcompiler.analysis.qor.sta import positive_frequency_mhz
from chipcompiler.data.artifacts.names import POST_SYNTHESIS_STA_CORNER
from chipcompiler.data.types import StepEnum
from chipcompiler.engine.signoff.inputs import _is_record, _norm_key, is_postsyn_corner
from chipcompiler.engine.signoff.report_data import EvidenceProvenanceRecord
from chipcompiler.utility import JsonObject

_POST_SYNTHESIS = POST_SYNTHESIS_STA_CORNER
_OVERALL_ALIASES = (
    "sta_frequency_mhz",
    "Frequency [MHz]",
    "frequency_mhz",
    "fmax",
    "achieved_frequency",
    "summary.setup.frequency_mhz",
    "setup.frequency_mhz",
    "summary.frequency_mhz",
)
_REG2REG_ALIASES = (
    "sta_reg2reg_frequency_mhz",
    "Reg2Reg Frequency [MHz]",
    "reg2reg_frequency_mhz",
    "summary.setup.reg2reg_frequency_mhz",
    "setup.reg2reg_frequency_mhz",
    "summary.reg2reg_frequency_mhz",
)
_CORNER_FREQ_FIELDS = ("frequency_mhz", "reg2reg_frequency_mhz")
_CORNER_FIELD_SPECS = (
    (
        "frequency_mhz",
        "sta_frequency_mhz",
        _OVERALL_ALIASES,
        "frequency",
        "sta_worst_frequency_corner",
    ),
    (
        "reg2reg_frequency_mhz",
        "sta_reg2reg_frequency_mhz",
        _REG2REG_ALIASES,
        "reg2reg_frequency",
        "sta_worst_reg2reg_frequency_corner",
    ),
)
_SKIP_SUB_KEYS = frozenset(
    _norm_key(key) for key in ("corners", "signoff_metrics", "hold", _POST_SYNTHESIS)
)


@dataclass(frozen=True)
class ResolvedFrequencies:
    fmax_mhz: float | None
    reg2reg_fmax_mhz: float | None
    sta_fmax_unavailable: bool


@dataclass(frozen=True)
class _FreqMatch:
    explicit: bool
    value: float | None = None
    source_id: str = ""
    corner: str | None = None


@dataclass(frozen=True)
class _RawEntry:
    raw: object
    source_id: str
    corner: str | None
    nested: bool = False
    unavailable: bool = False


@dataclass(frozen=True)
class _CornerEvidence:
    rejected: set[str]
    null_corners: dict[str, set[str]]
    valid_null_only: dict[str, bool]
    resolved_values: dict[str, dict[str, float]]
    unattr_nested: dict[str, float]
    matches: dict[str, _FreqMatch]


_ABSENT = _FreqMatch(explicit=False)


def _dict_key(container: object, alias: str) -> tuple[bool, object, str]:
    if not isinstance(container, dict):
        return False, None, ""
    if alias in container:
        return True, container[alias], alias
    target = _norm_key(alias)
    for key, value in container.items():
        if isinstance(key, str) and _norm_key(key) == target:
            return True, value, key
    return False, None, ""


def _owner_corner(owners: tuple[dict, ...], corner_key: str | None) -> str | None:
    """Resolve corner attribution innermost-first from the owning dicts of a measurement."""
    for owner in owners:
        for key in (corner_key, "corner") if corner_key else ("corner",):
            value = owner.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _walk_normalized_path(
    container: object, parts: tuple[str, ...]
) -> tuple[bool, object, str, tuple[dict, ...]]:
    """Walk nested dicts case/separator-insensitively, returning innermost-first owning dicts."""
    current = container
    matched_parts: list[str] = []
    owners: list[dict] = []
    for part in parts:
        if not isinstance(current, dict):
            return False, None, "", ()
        owners.append(current)
        found, current, matched = _dict_key(current, part)
        if not found:
            return False, None, "", ()
        matched_parts.append(matched)
    return True, current, ".".join(matched_parts), tuple(reversed(owners))


def _iter_nested_fields(
    container: object, field: str
) -> Iterator[tuple[object, str, tuple[dict, ...]]]:
    """Yield nested JSON setup containers and literal dotted keys in precedence order."""
    for parts in (("summary", "setup", field), ("setup", field), ("summary", field)):
        found, raw, matched, owners = _walk_normalized_path(container, parts)
        if found:
            yield raw, matched, owners
        found, raw, matched = _dict_key(container, ".".join(parts))
        if found and isinstance(container, dict):
            yield raw, matched, (container,)


def _canonical_stage_sources(
    inputs: dict, step_name: StepEnum, fallback_stage: dict | None
) -> list[dict]:
    """Return non-empty stage sources in canonical priority order without mutating them."""
    sources: list[dict] = []
    raw_sources = inputs.get("step_metric_sources")
    parts = raw_sources.get(step_name) if isinstance(raw_sources, dict) else None
    if isinstance(parts, list) and parts:
        sources.extend(dict(part) for part in parts if _is_record(part) and part)
    elif stage := JsonObject(inputs.get("step_metrics")).get_obj(step_name):
        sources.append(dict(stage))
    for source in ("step_summaries", "step_hotspots"):
        if stage := JsonObject(inputs.get(source)).get_obj(step_name):
            sources.append(dict(stage))
    if step_name == StepEnum.STA and _is_record(inputs.get("sta_timing_issues")):
        sources.append(dict(inputs["sta_timing_issues"]))
    if isinstance(fallback_stage, dict) and fallback_stage and not sources:
        sources.append(fallback_stage)
    return sources


def _is_postsyn(*owners: dict) -> bool:
    return is_postsyn_corner(_owner_corner(owners, None))


def _declared_unparseable_corners(sources: list[dict]) -> set[str]:
    rejected: set[str] = set()
    for stage in sources:
        for facts in (stage, stage.get("sta")):
            signoff = facts.get("signoff_metrics") if isinstance(facts, dict) else None
            if not isinstance(facts, dict) or not isinstance(signoff, dict):
                continue
            cov = signoff.get("coverage")
            if (
                isinstance(cov, dict)
                and not _is_postsyn(cov, signoff, facts, stage)
                and isinstance(raw := cov.get("unparseable_corners"), list)
            ):
                rejected.update(
                    n for n in raw if isinstance(n, str) and n and not is_postsyn_corner(n)
                )
            if isinstance(raw_corners := signoff.get("corners"), list):
                for item in raw_corners:
                    if (
                        isinstance(item, dict)
                        and not is_postsyn_corner(
                            _owner_corner((item, signoff, facts, stage), "sta_corner")
                        )
                        and item.get("availability") == "unparseable"
                        and isinstance(c := item.get("sta_corner"), str)
                        and c
                        and not is_postsyn_corner(c)
                    ):
                        rejected.add(c)
    return rejected


def _owners_with_raw(owners: tuple[dict, ...], raw: object) -> tuple[dict, ...]:
    return (raw, *owners) if isinstance(raw, dict) else owners


def _iter_raw_stage_entries(
    sources: list[dict], spec: tuple[str, str, tuple[str, ...], str, str]
) -> Iterator[_RawEntry]:
    """Yield stage frequency entries in canonical precedence order with owner-scoped corners."""
    field, primary_key, aliases, group, corner_key = spec
    targets = [_norm_key(alias) for alias in aliases]

    def _entry(
        raw: object, src: str, owners: tuple[dict, ...], *, nested: bool = False
    ) -> _RawEntry:
        value = raw["value"] if not nested and isinstance(raw, dict) and "value" in raw else raw
        return _RawEntry(
            value, src, _owner_corner(_owners_with_raw(owners, raw), corner_key), nested
        )

    # 1. Metric-array records.
    for stage in reversed(sources):
        metrics = stage.get("metrics")
        if not isinstance(metrics, list):
            continue
        for item in metrics:
            if not isinstance(item, dict) or "value" not in item:
                continue
            item_id = str(item.get("id") or "")
            norm_id, norm_name = _norm_key(item_id), _norm_key(str(item.get("display_name") or ""))
            for alias, target in zip(aliases, targets, strict=True):
                if norm_id == target or norm_name == target:
                    yield _entry(item["value"], item_id or alias, (item, stage))
                    break

    # 2. Direct canonical primary key.
    for stage in reversed(sources):
        if primary_key in stage:
            yield _entry(stage[primary_key], primary_key, (stage,))

    # 3. Nested JSON setup paths (innermost owner corner beats outer wrapper).
    for stage in reversed(sources):
        for raw, matched, owners in _iter_nested_fields(stage, field):
            yield _entry(raw, matched, owners, nested=True)

    # 4. Signoff summary entries (minimum_mhz, unavailable, or incomplete).
    for stage in reversed(sources):
        sta_sub = stage.get("sta")
        fact_pairs = [("", stage), *(("sta.", sta_sub) for _ in (1,) if isinstance(sta_sub, dict))]
        for prefix, facts in fact_pairs:
            signoff = facts.get("signoff_metrics")
            entry = signoff.get(group) if isinstance(signoff, dict) else None
            if not isinstance(signoff, dict) or not isinstance(entry, dict) or not entry:
                continue
            owners = (
                (entry, signoff, facts, stage) if facts is not stage else (entry, signoff, stage)
            )
            corner = _owner_corner(owners, corner_key)
            base, status = f"{prefix}signoff_metrics.{group}", entry.get("status")
            if status == "unavailable":
                yield _RawEntry(None, f"{base}.status", corner, unavailable=True)
            elif "minimum_mhz" in entry:
                yield _entry(entry.get("minimum_mhz"), f"{base}.minimum_mhz", owners)
            elif status == "incomplete":
                yield _RawEntry(None, f"{base}.status", corner)

    # 5. Presence-aware flat and one-level nested aliases.
    for stage in reversed(sources):
        for alias in aliases:
            found, raw, matched = _dict_key(stage, alias)
            if found:
                yield _entry(raw, matched, (stage,))
        for key, sub in stage.items():
            if (
                not isinstance(sub, dict)
                or _norm_key(key) in _SKIP_SUB_KEYS
                or is_postsyn_corner(key)
            ):
                continue
            for alias in aliases:
                found, raw, matched = _dict_key(sub, alias)
                if found:
                    yield _entry(raw, f"{key}.{matched}", (sub, stage))


def _corner_report_sources(
    inputs: dict, sources: list[dict]
) -> list[tuple[dict, tuple[dict, ...]]]:
    pairs: list[tuple[dict, tuple[dict, ...]]] = []
    for stage in sources:
        corners = stage.get("corners")
        if isinstance(corners, dict):
            pairs.append((corners, (corners, stage)))
    reports = inputs.get("sta_corner_reports")
    if isinstance(reports, dict):
        pairs.append((reports, ()))
    return pairs


def _corner_entry_owner(
    local_owners: tuple[dict, ...], outer: tuple[dict, ...], name: str, corner_key: str | None
) -> str:
    """Prioritize payload ownership, then outer POST_SYNTHESIS, then the corner map key."""
    explicit = _owner_corner(local_owners, corner_key)
    if explicit is not None:
        return explicit
    if is_postsyn_corner(_owner_corner(outer, corner_key)):
        return _POST_SYNTHESIS
    return name


def _analyze_corners(
    inputs: dict, sources: list[dict], declared_rejected: set[str]
) -> _CornerEvidence:
    """Validate corner reports and corner-attributed stage evidence once."""
    rejected = set(declared_rejected)
    report_nested: dict[str, dict[str, tuple[object, str]]] = {}
    report_flat: dict[str, dict[str, tuple[object, str]]] = {}
    stage_nested: dict[str, dict[str, tuple[object, str]]] = {}
    stage_flat: dict[str, dict[str, tuple[object, str]]] = {}
    corner_names: list[str] = []
    seen: set[str] = set()

    def _register(name: str) -> None:
        if name not in seen:
            seen.add(name)
            corner_names.append(name)

    for corners, outer in _corner_report_sources(inputs, sources):
        for name, payload in corners.items():
            if is_postsyn_corner(name) or not _is_record(payload):
                continue
            for key, _, _, _, corner_key in _CORNER_FIELD_SPECS:
                seen_owners: set[str] = set()
                for nraw, nsrc, nowners in _iter_nested_fields(payload, key):
                    owner = _corner_entry_owner(
                        _owners_with_raw(nowners, nraw), outer, name, corner_key
                    )
                    if not is_postsyn_corner(owner) and owner not in seen_owners:
                        seen_owners.add(owner)
                        if owner not in rejected:
                            _register(owner)
                            report_nested.setdefault(owner, {})[key] = (nraw, nsrc)
                ff, fraw, fsrc = _dict_key(payload, key)
                if ff:
                    owner = _corner_entry_owner(
                        _owners_with_raw((payload,), fraw), outer, name, corner_key
                    )
                    if not is_postsyn_corner(owner) and owner not in rejected:
                        _register(owner)
                        report_flat.setdefault(owner, {})[key] = (fraw, fsrc)

    unavailable_corners: dict[str, set[str]] = {field: set() for field in _CORNER_FREQ_FIELDS}
    unattr_nested: dict[str, object] = {}
    unattr_flat: dict[str, object] = {}
    for spec in _CORNER_FIELD_SPECS:
        field = spec[0]
        for entry in _iter_raw_stage_entries(sources, spec):
            name = entry.corner
            if name is None:
                if not entry.unavailable:
                    (unattr_nested if entry.nested else unattr_flat).setdefault(field, entry.raw)
                continue
            if is_postsyn_corner(name) or name in rejected:
                continue
            _register(name)
            if entry.unavailable:
                unavailable_corners[field].add(name)
                continue
            bucket = stage_nested if entry.nested else stage_flat
            bucket.setdefault(name, {}).setdefault(field, (entry.raw, entry.source_id))

    unattr_invalid = any(
        (raw := unattr_nested[key] if key in unattr_nested else unattr_flat[key]) is not None
        and positive_frequency_mhz(raw) is None
        for key in _CORNER_FREQ_FIELDS
        if key in unattr_nested or key in unattr_flat
    )
    unattr_null = {
        key
        for key in _CORNER_FREQ_FIELDS
        if (
            (key in unattr_nested and unattr_nested[key] is None)
            or (key not in unattr_nested and key in unattr_flat and unattr_flat[key] is None)
        )
    }
    unattr_nested_values: dict[str, float] = {}
    for key, raw in unattr_nested.items():
        if raw is not None and (val := positive_frequency_mhz(raw)) is not None:
            unattr_nested_values[key] = val
    saw_explicit: dict[str, bool] = {
        field: bool(
            rejected or unattr_invalid or field in unattr_null or unavailable_corners[field]
        )
        for field in _CORNER_FREQ_FIELDS
    }
    null_corners: dict[str, set[str]] = {
        field: set(unavailable_corners[field]) for field in _CORNER_FREQ_FIELDS
    }
    report_saw_field: dict[str, bool] = dict.fromkeys(_CORNER_FREQ_FIELDS, False)
    resolved_values: dict[str, dict[str, float]] = {field: {} for field in _CORNER_FREQ_FIELDS}
    report_best: dict[str, tuple[float, str, str] | None] = dict.fromkeys(_CORNER_FREQ_FIELDS)

    for name in corner_names:
        resolved: dict[str, tuple[float | None, str, bool]] = {}
        invalid = False
        for key in _CORNER_FREQ_FIELDS:
            r_nest = report_nested.get(name, {}).get(key)
            s_nest = stage_nested.get(name, {}).get(key)
            r_flat = report_flat.get(name, {}).get(key)
            s_flat = stage_flat.get(name, {}).get(key)
            picked = (
                (*r_nest, True)
                if r_nest is not None
                else (*s_nest, False)
                if s_nest is not None
                and (s_nest[0] is None or positive_frequency_mhz(s_nest[0]) is None)
                else (*r_flat, True)
                if r_flat is not None
                else (*s_nest, False)
                if s_nest is not None
                else (*s_flat, False)
                if s_flat is not None
                else None
            )
            if picked is None:
                continue
            raw, src, from_report = picked
            if raw is None:
                resolved[key] = (None, src, from_report)
            elif (valid := positive_frequency_mhz(raw)) is None:
                invalid = True
                break
            else:
                resolved[key] = (valid, src, from_report)
        if invalid:
            rejected.add(name)
            for key in _CORNER_FREQ_FIELDS:
                saw_explicit[key] = True
            continue
        for key, (value, source_id, from_report) in resolved.items():
            saw_explicit[key] = True
            report_saw_field[key] = report_saw_field[key] or from_report
            if value is None or name in unavailable_corners[key]:
                null_corners[key].add(name)
                continue
            resolved_values[key][name] = value
            if from_report and ((cur := report_best[key]) is None or value < cur[0]):
                report_best[key] = (value, name, source_id)

    matches: dict[str, _FreqMatch] = {}
    valid_null_only: dict[str, bool] = {}
    for key in _CORNER_FREQ_FIELDS:
        winner = report_best[key]
        valid_null_only[key] = bool(
            rejected
            or unattr_invalid
            or key in unattr_null
            or null_corners[key]
            or (report_saw_field[key] and winner is None)
        )
        matches[key] = (
            _FreqMatch(explicit=True, value=winner[0], source_id=winner[2], corner=winner[1])
            if winner is not None
            else _FreqMatch(explicit=saw_explicit[key])
        )
    return _CornerEvidence(
        rejected, null_corners, valid_null_only, resolved_values, unattr_nested_values, matches
    )


def _select_stage_candidate(
    sources: list[dict],
    spec: tuple[str, str, tuple[str, ...], str, str],
    *,
    invalid_corners: set[str],
    valid_null_only: bool,
    resolved_values: dict[str, float] | None = None,
    unattr_nested_value: float | None = None,
) -> tuple[_FreqMatch, bool]:
    """Select the first eligible stage candidate using one shared eligibility rule."""
    if not sources:
        return _ABSENT, False
    entries = list(_iter_raw_stage_entries(sources, spec))
    saw_superseded = False
    for entry in entries:
        if not entry.unavailable or is_postsyn_corner(entry.corner):
            continue
        if entry.corner is not None:
            saw_superseded = True
            continue
        return _FreqMatch(explicit=True, source_id=entry.source_id, corner=None), False

    seen_owners: set[str | None] = set()
    min_pool = list(resolved_values.values()) if resolved_values else []
    if not valid_null_only and unattr_nested_value is not None:
        min_pool.append(unattr_nested_value)
    target_min = min(min_pool) if min_pool else None
    for entry in entries:
        if entry.unavailable or is_postsyn_corner(entry.corner):
            continue
        if (
            entry.corner in invalid_corners
            or (valid_null_only and entry.corner is None)
            or (entry.corner is None and not entry.nested and unattr_nested_value is not None)
            or (value := positive_frequency_mhz(entry.raw)) is None
            or (
                resolved_values
                and entry.corner in resolved_values
                and value != resolved_values[entry.corner]
            )
        ):
            saw_superseded = True
            continue
        if entry.corner in seen_owners:
            continue
        seen_owners.add(entry.corner)
        if target_min is not None and value > target_min:
            saw_superseded = True
            continue
        return _FreqMatch(
            explicit=True, value=value, source_id=entry.source_id, corner=entry.corner
        ), False
    return _FreqMatch(explicit=saw_superseded), saw_superseded


def _resolve_measured_frequency(
    sta_sources: list[dict],
    corners: _CornerEvidence,
    *,
    store,
    provenance: list | None,
    metric: str,
    spec: tuple[str, str, tuple[str, ...], str, str],
    stage_name: StepEnum = StepEnum.STA,
    extra_invalid: set[str] | None = None,
    unit: str = "",
) -> tuple[bool, float | None]:
    """Shared measured-frequency resolution and provenance policy."""
    field = spec[0]
    invalid = (
        corners.rejected
        | corners.null_corners[field]
        | (extra_invalid or set())
        | {_POST_SYNTHESIS}
    )
    corner = corners.matches[field]
    stage, superseded = _select_stage_candidate(
        sta_sources,
        spec,
        invalid_corners=invalid,
        valid_null_only=corners.valid_null_only[field],
        resolved_values=corners.resolved_values[field],
        unattr_nested_value=corners.unattr_nested.get(field),
    )
    chosen = (
        stage
        if stage.value is not None and (corner.value is None or stage.value <= corner.value)
        else corner
        if corner.value is not None
        and (stage.value is not None or not stage.explicit or superseded)
        else _ABSENT
    )
    if chosen.value is not None:
        if provenance is not None:
            provenance.append(
                EvidenceProvenanceRecord(
                    "Timing",
                    metric,
                    chosen.value,
                    unit,
                    "VERIFIED",
                    stage_name,
                    chosen.corner,
                    stage_name,
                    chosen.source_id,
                    getattr(store, "run_id", None) or "run_latest",
                    getattr(store, "timestamp", ""),
                )
            )
        return True, chosen.value
    return stage.explicit or corner.explicit, None


def stage_rejected_corners(
    inputs: dict, store, stage_name: StepEnum, base_rejected: frozenset[str] = frozenset()
) -> frozenset[str]:
    """Return unparseable/invalid corners for *stage_name* combined with *base_rejected*."""
    stage_data = store.stage(stage_name) if store is not None else None
    stage_list = _canonical_stage_sources(inputs, stage_name, stage_data)
    if not stage_list and stage_name != StepEnum.STA:
        return base_rejected
    stage_inputs = inputs if stage_name == StepEnum.STA else {}
    rejected = _analyze_corners(
        stage_inputs, stage_list, _declared_unparseable_corners(stage_list) | set(base_rejected)
    ).rejected
    return frozenset(rejected)


def corner_setup_wns(
    inputs: dict, store, rejected: frozenset[str]
) -> tuple[float, str, str] | None:
    """Return worst valid non-POST_SYNTHESIS corner setup WNS as (value, corner, source_id)."""
    from chipcompiler.engine.signoff.inputs import _parse_number

    sta_sources = _canonical_stage_sources(
        inputs, StepEnum.STA, store.stage(StepEnum.STA) if store is not None else None
    )
    corner_wns: dict[str, tuple[float, str]] = {}
    for c_src, outer in _corner_report_sources(inputs, sta_sources):
        for name, payload in c_src.items():
            if is_postsyn_corner(name) or not _is_record(payload):
                continue
            candidates = [
                *((raw, src, owners) for raw, src, owners in _iter_nested_fields(payload, "wns")),
                *((payload.get(k), k, (payload,)) for k in ("setup_wns", "wns")),
            ]
            for raw, src, owners in candidates:
                owner = _corner_entry_owner(
                    _owners_with_raw(owners, raw), outer, name, "sta_worst_setup_corner"
                )
                if (
                    not is_postsyn_corner(owner)
                    and owner not in rejected
                    and (val := _parse_number(raw)) is not None
                ):
                    corner_wns[owner] = (val, src)
                    break
    if not corner_wns:
        return None
    corner, (val, src) = min(corner_wns.items(), key=lambda item: item[1][0])
    return val, corner, src


def resolve_sta_frequencies(
    inputs: dict,
    *,
    store=None,
    provenance: list | None = None,
    target_clock_period_ns: float | None = None,
    setup_wns_ns: float | None = None,
) -> ResolvedFrequencies:
    """Resolve overall and Reg2Reg Fmax under one precedence and validation policy."""

    def _stage_sources(stage: StepEnum) -> list[dict]:
        return _canonical_stage_sources(
            inputs, stage, store.stage(stage) if store is not None else None
        )

    sta_sources = _stage_sources(StepEnum.STA)
    corners = _analyze_corners(inputs, sta_sources, _declared_unparseable_corners(sta_sources))
    ctx = {"store": store, "provenance": provenance}
    overall_explicit, fmax_mhz = _resolve_measured_frequency(
        sta_sources, corners, metric="Achieved Fmax", spec=_CORNER_FIELD_SPECS[0], **ctx
    )
    sta_fmax_unavailable = overall_explicit and fmax_mhz is None

    if not overall_explicit:
        sta_invalid = corners.rejected | corners.null_corners["frequency_mhz"]
        for stage_name in (StepEnum.ROUTING, StepEnum.CTS):
            if not (stage_list := _stage_sources(stage_name)):
                continue
            stage_corners = _analyze_corners(
                {}, stage_list, _declared_unparseable_corners(stage_list) | sta_invalid
            )
            _, fmax_mhz = _resolve_measured_frequency(
                stage_list,
                stage_corners,
                metric="Achieved Fmax",
                spec=_CORNER_FIELD_SPECS[0],
                stage_name=stage_name,
                extra_invalid=sta_invalid,
                **ctx,
            )
            if fmax_mhz is not None:
                break
        if fmax_mhz is None and target_clock_period_ns is not None:
            min_period = target_clock_period_ns - (setup_wns_ns or 0)
            if min_period > 0:
                fmax_mhz = round(1000 / min_period, 2)

    _, reg2reg_fmax_mhz = _resolve_measured_frequency(
        sta_sources, corners, metric="Reg2Reg Fmax", spec=_CORNER_FIELD_SPECS[1], unit="MHz", **ctx
    )
    return ResolvedFrequencies(fmax_mhz, reg2reg_fmax_mhz, sta_fmax_unavailable)
