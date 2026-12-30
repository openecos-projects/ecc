# ECC QoR Reference (Quality Scoring · Feasibility Gates · Evidence & Diagnosis)

In workspace paths, `NN` denotes the step index. Read the actual directory name from the matching `steps[].directory` in `home/flow.json`.

This manual documents ECC's current QoR scheme (**ECC-QoR V5**, report `schema_version: 3`) for engineers using the ECC CLI and ECOS Studio: how scores are computed, how to read the report, which parameters apply, and how to use the diagnoses. All formulas, thresholds, and defaults match the current implementation.

- Command usage and installation → [ECC CLI User Guide](ecc-user-guide.en.md); first run from zero → [Tutorial](ecc-tutorial.en.md)
- Per-step tool configuration → [ECC Flow Tool Configuration Reference](ecc-config-ref.en.md)
- Per-step IDs, units and source fields → [Step metrics reference](ecc-step-metrics.en.md)
- [Project tuning](project-tuning.en.md) compares workspace measurements and previews a change and its resource cost.
- The flow does not have to be complete: QoR evaluates whatever stages have run (unexecuted stages are treated as "not verified", see §2.2).

## 0. The Big Picture

```mermaid
graph LR
    A["Per-step artifacts<br/>qor_metrics.json / qor_summary.json<br/>power_analysis.step.json"] --> B["ECC QoR V5 engine<br/>(single scorer)"]
    B --> C["home/qor_report.json<br/>auto-refreshed after each step"]
    C --> D["ECOS Studio<br/>(renderer: 5-dim breakdown / gates / diagnoses)"]
    B --> E["ecc report qor<br/>text report → signoff/*.txt"]
```

Three design principles explain every line of the output:

1. **Quality ≠ Feasibility ≠ Evidence** (§2). However high the five quality scores are, a failed blocking gate pins the final composite to 0. Unverified feasibility withholds the final score (NOT_RATED), while an interim score can show progress.
2. **Relative baselines, comparable across designs** (§3). Interconnect quality is scored as inflation relative to the HPWL geometric lower bound — not against absolute wirelength thresholds — so a 50,000 µm route on a large design compares directly with a 3,000 µm route on a small one.
3. **Missing data is explicitly UNKNOWN** (§2.3). "Measured zero" (e.g., DRC count = 0 — good news) and "not measured" (stage skipped / report corrupt — unknown) are strictly distinguished; the latter never becomes a zero score.

## 1. Quick Start

### 1.1 Where to see QoR

| Entry point | Artifact | Refresh |
|---|---|---|
| Flow engine (automatic) | `<workspace>/home/qor_report.json` (machine-readable, schema_version 3, see §10) | After every successful step (including skips of already-succeeded steps) |
| `ecc report qor` | `<workspace>/signoff/<design>_qor_report.txt` | By default also refreshes `home/qor_report.json` from the same snapshot (failure only warns). With `-o PATH`, writes only the requested report. |
| `ecc report qor --json` | Current analysis in `[0].qor` | Read-only (`status=ok`, no `path`) unless `-o PATH` is given. With `-o`, writes only that report (`status=written`, `path`). |
| ECOS Studio | Project dashboard QoR card, 5-dimension breakdown, diagnosis list | Reads `home/qor_report.json`; missing or stale → NOT_RATED (§10.2) |

```bash
ecc report qor --project gcd          # writes signoff/gcd_qor_report.txt
ecc report qor --compare ws_0001      # compare against a baseline workspace
ecc report qor --plain                # key=value summary (script-friendly)
ecc report qor -o /tmp/qor.txt        # custom output path
```

`--plain` summary fields: `overall_score` (composite or null), `qor_status` (GREEN/YELLOW/ORANGE/RED/FAIL/NOT_RATED), `gate_status` (feasibility status), `dimensions[]` (per-dimension score/state).

### 1.2 Reading a report

Start with `feasibility.verdict` and `closure_gap`. The CLI reports `PASS`, `TIMING_FAIL`, `PHYSICAL_FAIL` or `INCOMPLETE` in `gate_status`. The legacy `feasibility.status` remains for scoring compatibility. Inspect the lowest evaluated dimension and its source features (§3), then follow its diagnoses and suggested trials (§7). Section 4.4 shows a balanced-profile calculation.

## 2. Three Semantic Layers: Quality, Feasibility, Evidence

### 2.1 Physical Quality Qphys (five coordinates)

```
Qphys = (Q_T, Q_I, Q_A, Q_P, Q_R), each ∈ [0, 100] or null (explicit UNKNOWN)
```

| Dimension | Principal evidence |
|---|---|
| Timing | Signed setup and hold slack, setup TNS and electrical violations |
| Interconnect | Wirelength inflation, placement congestion, routing overflow, violations and vias per pin |
| Area | Pre-filler core logic utilization and backend area growth |
| Power | Total power relative to a budget or baseline |
| Robustness | Clock distribution, corner spread, IR/EM and coupling |

A dimension with insufficient inputs is UNKNOWN and its weight is omitted.

### 2.2 Physical Feasibility

Feasibility answers "can this layout be signed off", reduced from the applicable blocking gates (details in §5):

```
PHYSICAL_FAIL (a blocking gate failed) ≻ UNKNOWN (corrupt evidence) ≻ NOT_VERIFIED (stage not executed) ≻ PASS
```

- **PHYSICAL_FAIL ⇒ composite is pinned to 0**: excellent area or power can never mask an unmanufacturable chip.
- **Unverified ≠ failed**: a signoff stage that did not run successfully → `NOT_VERIFIED`; a stage that ran but whose evidence is missing or corrupt (e.g., no hold report — ECC's hold STA output is optional) → `UNKNOWN`. Both withhold the final score (NOT_RATED); neither is a failure.

### 2.3 Missing-data trichotomy

| State | Meaning | Example |
|---|---|---|
| Measured zero | The quantity was measured and equals zero — high-confidence evidence | `drc_count = 0`, `egr_total = 0` |
| UNKNOWN | The stage ran but its report is missing/corrupt/unparseable | missing qor_metrics.json → affected dimensions null; a gate metric whose evidence artifact (its `source.path`, e.g. `feature/lvs.step.json`) was deleted or is newer than the cached `qor_metrics.json` (stale cache) → that gate UNKNOWN |
| NOT_APPLICABLE | A prerequisite stage was intentionally omitted or a structural precondition fails | Q_P with neither budget nor baseline; cross-stage ratios with incompatible net populations |

## 3. How Each Dimension Is Computed

The equations below use the default calibration. `clip(x)` clamps to [0, 1]. The cost function `C(x; a,b) = clip((b−x)/(b−a))` gives full credit through a and falls linearly to zero at b.

### 3.1 Timing quality (Q_T)

Use signed worst setup slack WS from `sta_setup_wns` and a positive clock period T in ns. WNS = min(0, WS) is the clamped violation. For WS ≥ 0 interpolate linearly through (WS/T, score) = (0, 50), (0.05, 90), (0.10, 100), then hold at 100. For WS < 0 let w = max(0, 1 − |WS|/(0.20T)). With setup TNS, setup scores 50·(0.7w + 0.3/(1 + ln(1 + |TNS|/T))). Without TNS it scores 50w.

Hold uses physical nanoseconds at every clock frequency. Interpolate through (−0.20 ns, 0), (0 ns, 50), (+0.03 ns, 100), clipping at the endpoints. Use setup alone when hold is unavailable. With both measured, use 75% setup and 25% hold if both slacks are nonnegative, otherwise take the lower score. Multiply by 1 − P_drv. For D transition, capacitance and fanout violations in total, P_drv = min(0.30, 0.04·ln(1+D) + 0.5D/max(100, net count)). Use 100 for an absent net count. Without a positive count the penalty is zero. Setup WS above 0.20T can indicate an over-provisioning opportunity. A negative slack or score below 60 yields FAIL. Thin setup or hold margin, or a score below 80, yields WATCH before checking for OPPORTUNITY.

### 3.2 Interconnect quality (Q_I)

Within placement, inflation is GRWL/HPWL. Across compatible net populations, RWL/HPWL = (GRWL/HPWL)·(RWL/GRWL). A missing or nonpositive denominator leaves the ratio unknown. CTS can change the total net population. `F_RT_I_SIGNAL` measures signal wirelength inflation, excluding clock-tree additions from the comparison.

Use core-only EGR statistics when available and placement-wide measurements otherwise. With N core GCells, severity S is the maximum of available terms below (zero when none are available).

| Term | Contribution to S |
|---|---|
| S_rudy | clip(RUDY_max) |
| S_frac (overflow footprint) | clip(overflowing core GCell fraction / 0.02) |
| S_vol (overflow volume) | clip(EGR_total / max(50, 0.03N)), or clip(EGR_total/100) without N |
| 0.6·S_peak (weighted peak) | 0.6·clip((EGR_max − 2)/20) |

Before routing, Q_I = 100·C(inflation; 1.25, 1.75)·(1−S). After routing, use compatible total inflation, then signal-only routed length / placement HPWL, then placement inflation with its placement calibration, in order of availability. Blend Q_wl, Q_cong and Q_via, dividing by the sum of the available weights.

| Component | Weight | Score |
|---|---:|---|
| Wirelength | 0.55 | 100·C(inflation; 1.25, 1.85) |
| Congestion | 0.30 | 100·(1−effective severity) |
| Via burden | 0.15 | 100·C(`F_RT_VIA_PER_PIN`; 2.5, 5.0), dimensionless via count / positive pin count |

For measured layer-assignment overflow LA, use the larger of clip(LA/max(50, 0.02N)) and historical severity (use 100 as denominator without N). Historical severity is min(0.15, 0.35S) when LA = 0 and the detailed-routing violation count DR is zero or unavailable, otherwise 0.5S. Without LA, use min(0.25, 0.5S) when DR = 0, otherwise S. Multiply the blend by 1 − P_dr, where positive DR gives P_dr = min(0.80, 0.20 + 0.15·ln(1+DR)), otherwise zero.

### 3.3 Area quality (Q_A)

Measure pre-filler standard-cell logic area / (core area − macro area). If layout facts are unavailable, use the reported core utilization. Excluding IO pads, macros and filler keeps the numerator and usable placement area comparable. Let L = 0.45, relaxed to 0.30 when pad area exceeds core area, or pads are present and die area exceeds 2.5 times core area. Q_util rises linearly from 0 at zero utilization to 100 at L, stays at 100 through 0.78, then falls linearly to zero at 0.90. With backend area growth relative to initial standard-cell logic area, Q_grow = 100·C(growth; 1.20, 1.60) and Q_A = 0.60 Q_util + 0.40 Q_grow. Otherwise use Q_util alone.

Below 1,000 synthesis cells the growth thresholds rise to at least 1.35 and 1.85. For MPC66 below 2,000 cells, L falls to 0.12 if pad-limited or if standard-cell or core utilization is at most 0.25 (built-in priors).

### 3.4 Power quality (Q_P)

Divide total power (dynamic + leakage) by the positive declared budget, using consistent units (`qor_power_budget_w` is in watts). An optional `qor_power_baseline_w` supplies a reference when the budget is absent. With neither reference or with missing total power, Q_P is null. Score 100 through 70% of the reference, interpolate to 60 at 100%, then to zero at 130%. Above 130% the score stays zero. The report identifies the power measurement source (signoff or synthesis estimate).

### 3.5 Robustness quality (Q_R)

Average the available contributors with the weights below. With none available, Q_R is null.

| Contributor | Weight | Score |
|---|---:|---|
| CTS | 0.30 | Prefer 100·C(skew/T; 0.05, 0.12). Otherwise use 100·(1−clip(imbalance)), with scoring imbalance = max(0, B_max−B_min−1)/max(4, B_max). |
| PVT | 0.30 | Average available setup and hold spread scores. Setup uses 100·C((max WS−min WS)/(T−min WS); 0.50, 0.85). The denominator is worst path delay, so a period change alone leaves the ratio invariant. Hold uses 100·C(max hold−min hold in ns; 0.20, 0.50). |
| IR/EM | 0.25 | EMIR drop as a supply fraction scores 100·C(drop; 0.02, 0.10). For positive EM violations E multiply by 1−min(0.50, 0.15·ln(1+E)). |
| SI | 0.15 | RCX coupling capacitance / total capacitance scores 100·C(fraction; 0.45, 0.75). |

### 3.6 Dimension state mapping

Quality coordinate → display state (timing excepted; it uses the TimingState of §3.1): `≥80 → PASS`; `60–80 → WATCH`; `<60 → FAIL`.

## 4. Composite Q_summary and Status Colors

### 4.1 Rules

```
Q_summary = 0.0                          if Feasibility = PHYSICAL_FAIL (veto invariant)
          = null (NOT_RATED)             if Feasibility ∈ {NOT_VERIFIED, UNKNOWN}
          = null (NOT_RATED)             if PASS but no dimension is evaluable
          = 0.80 · Σ(w_d · Q_d) / Σ(w_d) + 0.20 · min(Q_d)        otherwise — normalized over evaluated dimensions only
```

**Weight re-normalization** is the key semantic: when Q_P is null (no power reference), the remaining weights re-normalize so a perfect design still scores 100 — unlike the legacy scheme, where a missing power dimension silently capped the score at 75.

**Coverage and provisional band**: re-normalization means missing evidence can raise the composite (a weak dimension that is not measured no longer drags the mean down). The composite number is unchanged, but `scalar_summary.coverage` (sum of the profile weights of the evaluated dimensions, 0–1) is published, and when `coverage < 1` the report sets `scalar_summary.band_provisional: true` and the text report shows `Status: GREEN (provisional)` plus `Coverage: 85.0%`. Read a provisional band as "at best this band, for the evaluated dimensions only". Both fields are `null`/`false` for `FAIL` and `NOT_RATED`; they are optional in `qor_report.json` (schema_version stays 3).

### 4.2 Design-intent profiles

Four preset weight profiles (selected with the `qor_profile` parameter, §8):

| Profile | Q_T | Q_I | Q_A | Q_P | Q_R |
|---|---|---|---|---|---|
| `balanced` (default) | 0.30 | 0.25 | 0.15 | 0.15 | 0.15 |
| `timing_critical` | 0.45 | 0.20 | 0.10 | 0.10 | 0.15 |
| `low_power` | 0.20 | 0.15 | 0.15 | 0.35 | 0.15 |
| `area_optimized` | 0.20 | 0.25 | 0.35 | 0.10 | 0.10 |

### 4.3 Status colors

`GREEN ≥90` / `YELLOW ≥75` / `ORANGE ≥60` / `RED <60`; a failed blocking gate → `FAIL` (score 0); unevaluated → `NOT_RATED` (score null). ECOS Studio's Home pass/fail line is 60, coinciding exactly with the RED boundary.

Timing and interconnect are primary. `low_power` also prioritizes power and `area_optimized` prioritizes area. Timing or interconnect below 40 forces RED. A primary score below 60 or a secondary score below 40 caps the band at ORANGE. A secondary score in [40, 60) caps it at YELLOW if neither evaluated core score is below 75, otherwise at ORANGE. Coverage below 0.70 also caps GREEN at YELLOW. These caps affect the band alone.

### 4.4 Worked example

With PASS feasibility, balanced weights and scores (100, 100, 100, null, 50), coverage is 0.85 and the weighted mean is 77.5/0.85 = 91.18. The reported score is 0.80·91.18 + 0.20·50 = 82.94. Robustness at 50 caps the band at YELLOW. With NOT_VERIFIED or UNKNOWN feasibility, `scalar_summary` stays null-scored and NOT_RATED. Optional `interim_summary` can show progress from evaluated dimensions. A blocking physical failure still forces the final score to zero.

## 5. Feasibility Gates (12)

| Gate | Stage | Input metric | Pass predicate |
|---|---|---|---|
| GATE_DRC | DRC | `drc_count` | == 0 |
| GATE_LVS | LVS | `lvs_count` | == 0 |
| GATE_ANTENNA | Antenna | `antenna_violation_count` | == 0 (`antenna_signal_net_count > 0`, `antenna_gate_pin_count > 0`; evaluated when `antenna_check` is in flow) |
| GATE_LEC | LEC | `post_route_lec` result JSON | `status == "proven"` with current evidence. Included only if the step is in the flow and not skipped. |
| GATE_SETUP_SLACK | STA | `sta_setup_wns` (WS) | ≥ 0.0 ns |
| GATE_HOLD_SLACK | STA | `sta_hold_wns` (WS) | ≥ 0.0 ns |
| GATE_SETUP_NVP | STA | `sta_setup_violation_count` | == 0 |
| GATE_HOLD_NVP | STA | `sta_hold_violation_count` | == 0 |
| GATE_MAX_TRANSITION | STA | `sta_max_transition_violation_count` | == 0 |
| GATE_MAX_CAPACITANCE | STA | `sta_max_capacitance_violation_count` | == 0 |
| GATE_MAX_FANOUT | STA | `sta_max_fanout_violation_count` | == 0 |
| GATE_HARDEN_ARTIFACTS | Harden | `harden_artifact_missing_count` | == 0 (GDS/LEF/LIB present) |

Key points:

- STA measures the setup and hold gates. `timing_optimization` owns their Sizer repairs. Check the path and constraints before selecting a remedy (§11).
- **RCX is not a gate** — parasitic-extraction corner coverage feeds the **evidence index** (§6): missing extraction lowers the evidence grade or triggers UNKNOWN, but it is not by itself a physical failure.
- An unavailable gate comes in two flavors: `not_verified` (the stage did not complete successfully) and `corrupt` (the stage succeeded but its evidence is missing/corrupt). The former → overall NOT_VERIFIED; the latter → UNKNOWN. Neither is FAIL.
- Intermediate-stage anomalies (detailed-routing violations, placement congestion overflow) only trigger feature-level WATCH/FAIL diagnoses — only **final signoff checks** that persist trigger PHYSICAL_FAIL.
- **Setup/hold slack gates are evaluated per corner** from the per-corner `qor_summary.json` files and cross-checked against the aggregate `sta_setup/hold_wns` and violation counts: any failing corner → FAIL (the worst corner decides); fewer valid corner summaries than `sta_expected_corner_count`, or a disagreement beyond 1.5 ps (slack) / any difference (violation total) → `corrupt` (UNKNOWN) with a `reason` on the gate. A workspace with no per-corner summaries at all is still decided by the aggregate alone.
- Timing gates carry a full slack view: `ws_ns` (signed), `wns_ns` (clamped), `tns_ns`, `nvp`, `worst_corner`.
- Both `qor.sta.drv_clean` (step summary / `home/checklist.json`, `blocking: false` / `policy: "warn"`) and the workspace `GATE_MAX_TRANSITION`, `GATE_MAX_CAPACITANCE`, and `GATE_MAX_FANOUT` gates (`blocks_tapeout: false`) are advisory: DRV violations are surfaced without triggering `PHYSICAL_FAIL` or vetoing the composite score while physical DRV repair is pending.

## 6. Evidence Completeness Index I_E

```
I_E = 100 × E_integrity × E_coverage × E_consistency (multiplicative, deliberately conservative)
States: HIGH ≥90 / MODERATE ≥70 / LIMITED ≥50 / INSUFFICIENT <50 / NOT_VERIFIED
```

| Component | Formula | Meaning |
|---|---|---|
| E_integrity | 1 − (parse failures + invalid selectors) / (analyzed steps + parse failures) | Parse health and provenance validity of the per-step qor_metrics.json |
| E_coverage | mean of the STA corner load ratio and the RCX SPEF coverage ratio | loaded = expected − missing; a domain with no expectation is skipped |
| E_consistency | pass rate of C1–C3 below | Semantic consistency checks |

Consistency checks:

- **C1**: `RWL ≥ place_hpwl` (counted only under compatible net populations; INCOMPATIBLE → not applicable);
- **C2**: `(WS ≥ 0) ⇔ (NVP = 0)` (counted only under identical scope/corner/endpoint population, preventing false penalties);
- **C2b**: per-corner `(WS ≥ 0) ⇔ (NVP = 0)` and per-corner vs aggregate STA agreement (same check as the slack gates; skipped when corners are missing, which E_coverage already penalizes);
- **C3**: `via_count > 0 ⇒ RWL > 0` (one-way topological sanity).

Additional rule: STA with setup-only output (no hold report) is downgraded from HIGH to MODERATE. Zero-denominator conditions are uniformly NOT_APPLICABLE — no division by zero, no fake perfect score.

## 7. Diagnoses and Intervention Hypotheses

A diagnosis is a **deterministic classification of observations** (it holds with certainty for the current metrics); an intervention is always only a **hypothesis** ("correlates with", never a causal promise), each carrying a `validation_procedure` that demands a trial run. All wording is non-causal ("margin was consumed across placement", never "placement caused").

The following severities order diagnoses within a priority tier (§11).

| Diagnosis type | diagnosis_id | Trigger | Severity |
|---|---|---|---|
| Signoff gate violation | `diag.signoff.<gate_id>` | corresponding gate failed | blocking 0.80 + 0.20·µ, advisory 0.50 + 0.25·µ (µ = normalized violation magnitude) |
| Quality bottleneck | `diag.quality.<dimension>` | dimension score < 80 | min(0.79, (100 − Q_d)/100) |
| Timing over-provisioning | `diag.timing.over_provisioned` | WS > 0.20·T_clk | (WS − τ_over)/(T_clk − τ_over) |
| Placement congestion | `diag.place.congestion` | S_cong > 0.25 (pre-route) or S_cong > 0.15 (post-route) | min(1, S_cong) |
| Routing congestion | `diag.route.congestion` | `route_la_total_overflow > 0` or `route_dr_total_violation_count > 0` | 0.79 |

Normalization bases for µ: setup slack `|WS| / (0.20 · T_clk)` and hold slack `|WS_hold| / 0.20 ns` (independent of clock period); DRC count/100; LVS count/50; Harden missing/3; NVP has no endpoint population in the artifacts, so any violation takes the full band (a known evidence-limited simplification).

Example interventions and public parameter knobs (the `parameter_knob` field): interconnect bottleneck → `route.bottom_layer` / `route.top_layer` or `place.route_area_adjust_stop_ratio` (requires a trial reroute); area → floorplan utilization targets; robustness → cts balancing and multi-corner skew targets. These are hypotheses; `route.dr_search_depth` is not a public `ecc param` key.

For each DRV gate, magnitude is clip(count / max(20, 0.01·route net count)), with denominator 20 when the population is unknown. Nonnegative hold slack below 0.03 ns (default), leakage above 40% of total power, and IR drop above 5% produce WATCH diagnoses. Repeated intervention hypotheses are deduplicated. EMIR checklist items `qor.emir.ir_drop` and `qor.emir.em_clean` use `policy="warn"`. After a successful EMIR step, voltage deviation above 5% or a positive evaluated EM violation count produces a warning. Missing measurements yield an unavailable item.

## 8. User-Configurable Parameters

QoR reads workspace parameters (the `[params]` table of `<workspace>/home/params.toml`, flat snake_case):

| Parameter | Values | Effect | Default |
|---|---|---|---|
| `qor_profile` | `balanced` / `timing_critical` / `low_power` / `area_optimized` | composite weight profile (§4.2) | `balanced` |
| `qor_power_budget_w` | positive number, **watts** (e.g., `0.5`) | declares the power budget, activating Q_P (§3.4) | see baseline fallback in §3.4 |
| `qor_power_baseline_w` | positive watts | optional power reference when budget is absent | undeclared |
| `qor_calibration_preset` | `default` / `ics55_9t` / `aggressive` / `conservative` | threshold set, recorded as `calibration_preset` | `default` |
| `qor_agent_priors_path` | file path, falling back to `ECC_AGENT_PRIORS_PATH` | schema v1 `agent_priors.json` calibration overlay | built-in ICS55 9T constants |
| `frequency_max` | positive, MHz | target frequency → T_clk = 1000/frequency_max, the basis for Q_T/Q_R and the guardbands | existing synthesis parameter (see the [configuration reference](ecc-config-ref.en.md)) |

Set the two public scoring parameters through the CLI.

```bash
ecc param set qor.profile timing_critical --workspace trial
ecc param set qor.power_budget_w 0.5 --workspace trial
```

- Invalid values (unknown profile, non-positive budget) do not abort: they degrade to the default and are surfaced as `CONFIG WARNING` lines in the report and in the `config_warnings` field.
- Metric inputs outside their physical range (e.g. `core_utilization` outside (0, 1], negative counts/areas/lengths) are dropped: the metric becomes UNKNOWN (not scored) and a `CONFIG WARNING` is emitted.
- A step `qor_metrics.json` that carries two records for the same metric id with different values makes that metric UNKNOWN (a gate on it is not verified) and adds a line to `config_warnings`; identical duplicates are accepted. The step runners (`QorMetrics`) apply the same rule per metric.
- `qor_profile` / `qor_power_budget_w` are part of the `ecc param` vocabulary
  (`qor.profile`, `qor.power_budget_w`; analysis-only, so setting them
  invalidates no step). A zero budget disables scoring. Only an absent budget permits baseline fallback.
- The optional calibration preset selects a threshold set. The profile independently selects dimension weights.

## 9. Data Sources and Metric Catalog

### 9.1 What the engine reads

| Source | Path | Purpose |
|---|---|---|
| Per-step metrics | `<step_dir>/analysis/qor_metrics.json` (schema_version 3, emitted by every step — **unchanged**) | metric values and provenance |
| Per-corner timing | `NN_sta_ecc/feature/<corner>/Cworst/qor_summary.json` | signed setup/hold WS, TNS, NVP; PVT dispersion |
| Power | `NN_power_analysis_ecc/feature/power_analysis.step.json` (`power_summary`, with legacy `power_summary.json` fallback; then `NN_synthesis_yosys/feature/post_synthesis/power_summary.json`) | P_total |
| Step states | `home/flow.json` | only steps whose state is `Success` are analyzed (stale artifacts after invalidation never score) |
| Parameters | `home/params.toml` | profile / budget / frequency |

When several steps emit the same metric id, selection prefers `project_role` (final > gate > trend) and, at equal priority, the later step wins.

### 9.2 Metric catalog consumed by the engine

These IDs describe inputs the workspace scoring engine can consume, including compatibility fields. See the [step metrics reference](ecc-step-metrics.en.md) for current step outputs, units and availability. For example, the engine can read `cts_inverter_count`, but the current CTS step does not emit a separate count. For the worst setup corner check `corner` on the `sta_setup_wns` record.

Synthesis: `synthesis_cell_area`, `synthesis_cell_count`, `synthesis_wire_count`;
Floorplan: `die_area`, `core_area`, `core_utilization`;
Placement: `place_hpwl`, `place_grwl`, `place_flute_wirelength`, `place_congestion_egr_overflow_max/total`, `place_rudy_utilization_max`, `place_lutrudy_utilization_max`;
CTS: `cts_buffer_count`, `cts_inverter_count`, `clock_path_max_buffer/min_buffer`, `clock_wirelength`;
Routing: `route_wirelength`, `route_via_count`;
RCX: `rcx_spef_file_count`, `rcx_expected/missing_corner_count`, `rcx_spef_parse_failure_count`, `rcx_worst_total/coupling_capacitance_ff`;
STA: `sta_setup/hold_wns` (signed WS), `sta_setup/hold_tns`, `sta_setup/hold_violation_count`, `sta_max_transition/max_capacitance/max_fanout_violation_count` (DRV counts summed over corners from `design_statistics`), `sta_frequency_mhz`, `sta_corner_count`, `sta_expected/missing_corner_count`, `sta_worst_setup_corner`;
Power analysis: `power_analysis_internal_uw`, `power_analysis_switching_uw`, `power_analysis_dynamic_uw`, `power_analysis_leakage_uw` (legacy `synthesis_power_*` workspaces remain readable);
Signoff: `drc_count`, `lvs_count`, `harden_artifact_missing_count`.

### 9.3 Derived feature catalog

| Feature | Formula | Epistemic class |
|---|---|---|
| F_SYN_LEAK_FRAC | P_leak / (P_dyn + P_leak) | EXACT_TRANSFORMATION |
| F_PWR_LEAK_FRAC | power_analysis P_leak / (P_dyn + P_leak) | EXACT_TRANSFORMATION |
| F_PLAN_DENSITY | synthesis_cell_area / core_area | DERIVED_ENGINEERING |
| F_PL_I_PLACE | GRWL / HPWL | DERIVED_ENGINEERING |
| F_PL_CONG_CONC | EGR_max / EGR_total | DERIVED_ENGINEERING |
| F_CTS_BUF_IMBAL | (B_max−B_min) / B_max | DERIVED_ENGINEERING |
| F_RT_I_ROUTE | RWL / GRWL | DERIVED_ENGINEERING (requires MAPPED compatibility) |
| F_RT_I_TOTAL | RWL / HPWL | DERIVED_ENGINEERING (requires MAPPED compatibility) |
| F_RT_VIA_DENSITY | via_count / RWL | DERIVED_ENGINEERING |
| F_RCX_CPL_FRAC | C_cpl / C_tot | DERIVED_ENGINEERING |
| F_STA_HEADROOM | WS / T_clk | DERIVED_ENGINEERING |
| F_STA_FREQ_MARGIN | (F_max − F_target) / F_target | DERIVED_ENGINEERING (diagnostic only) |
| F_STA_PVT_SETUP/HOLD/MAX_DISP | cross-corner WS range / T_clk | EMPIRICAL_STATISTICAL |
| F_STA_PVT_SETUP_SPREAD | (max WS − min WS) / (T − min WS) | DERIVED_ENGINEERING |
| F_STA_PVT_HOLD_SPREAD | max hold WS − min hold WS (ns) | DERIVED_ENGINEERING |
| F_RT_I_SIGNAL | Signal RWL / placement HPWL (§3.2) | DERIVED_ENGINEERING |
| F_RT_VIA_PER_PIN | Via count / pin count | DERIVED_ENGINEERING |
| S_CONG | Maximum of core footprint, volume, damped peak and RUDY (§3.2) | CALIBRATED_HEURISTIC |

Feature records identify source metrics and artifact selectors for tracing a diagnosis.

### 9.4 Step Evidence and Display Contracts

QoR-related files have separate responsibilities. The GUI consumes conclusions already produced by ECC; it does not reinterpret or rescore gates.

| File | Producer / version | Purpose and authority |
|---|---|---|
| `<step_dir>/analysis/qor_metrics.json` | every step; schema 3 | Raw metric records, units, and provenance. Required for step analysis. |
| `<step_dir>/analysis/qor_summary.json` | every step; **schema 4** (current writer) | Step-level QoR verdict: `analysis_revision`, `analysis_status` (`valid` / `incomplete`), `quality_status` (`pass` / `blocked` / `incomplete`), `gates[]`, and `missing_metrics[]`. Required for step analysis. |
| `<step_dir>/analysis/qor_hotspots.json` | every step; schema 3 | Optional hotspot index; absence is not a step failure. |
| `<workspace>/home/qor_report.json` | ECC QoR engine; schema 3, `scoring_engine: "qor-v4"` | Sole authority for workspace scoring and feasibility gates. The GUI never rescores. |
| `NN_sta_ecc/feature/<corner>/<view>/qor_summary.json` | STA timing tool; timing schema-1 shape | Per-corner raw setup/hold summaries reduced into workspace QoR. It shares a filename with the step-level `analysis/qor_summary.json` but has a different contract. |
| `NN_sta_ecc/analysis/sta_timing_issues.json` | STA; schema 1 | Required STA step evidence for timing-issue details. |
| `<workspace>/home/checklist.json` | signoff checklist; schema 3 | Aggregated signoff authority. `requirements_status` distinguishes `none` (no requirements) from `present` (requirements exist); `status` is `ready` / `attention` / `blocked`. |
| `<step_dir>/checklist.json` | refreshed on step completion; schema 3 | Evidence snapshot for that step. Aggregation prefers it and only backfills QoR gate items from `qor_summary.json` when the snapshot is absent. |
| `<workspace>/home/flow.json` | flow engine | Stores only the compact `checklist_status`: `status`, `blocked`, `failed_items`, `summary`, `requirements_status`, `revision`, `updated_at`, and `source`. Full checklist items are no longer copied here. `status` is `passed` only for a step that succeeded; the ready checklist of a step that failed or was cancelled is `unknown`, and a blocked item makes it `blocked`. |

`analysis_status` and `quality_status` describe different facts and must not be merged:

- `analysis_status: incomplete` means coverage is incomplete, for example a non-critical metric is missing; it is not a quality failure.
- `quality_status: blocked` means a current gate failed; `incomplete` means a gate cannot be decided because evidence is unavailable.
- `gates[].state` uses only `pass` / `failed` / `unavailable`; legacy schema-3 `status` / `hard_gates` are read for compatibility only.

The Engineering Snapshot v7 artifact index carries a `required` flag for every analysis file, and the GUI uses that flag to decide whether absence makes a step `incomplete`. QoR metrics/summary and STA timing issues are required; the hotspot index is optional. For report-only steps without QoR artifacts, Antenna Check and EMIR are advisory while Post-route LEC is required evidence.

## 10. JSON Report Contract (home/qor_report.json)

### 10.1 Structure (abridged; real field names)

```json
{
  "schema_version": 3,
  "scoring_engine": "qor-v4",
  "calibration_preset": "default",
  "design": "gcd",
  "workspace": "/home/user/ecc-demo/gcd/ws_0001",
  "timestamp": "2026-09-09T12:34:56.789012+00:00",
  "profile": "balanced",
  "tclk_ns": 20.0,
  "feasibility": {
    "status": "PASS",
    "gates": [
      {"id": "GATE_DRC", "stage": "DRC", "state": "passed",
       "predicate": "drc_count == 0", "blocks_tapeout": true,
       "metrics": ["drc_count"], "availability": null, "timing_slack": null},
      {"id": "GATE_SETUP_SLACK", "stage": "STA", "state": "passed",
       "predicate": "sta_setup_wns >= 0.0", "blocks_tapeout": true,
       "metrics": ["sta_setup_wns"], "availability": null,
       "timing_slack": {"ws_ns": 16.622, "wns_ns": 0.0, "tns_ns": 0.0,
                        "nvp": 0, "worst_corner": null}}
    ]
  },
  "evidence": {"index": 100.0, "state": "HIGH",
               "integrity": 1.0, "coverage": 1.0, "consistency": 1.0},
  "qor_record": {
    "timing":       {"key": "timing",       "value": 100.0, "state": "OPPORTUNITY", "features": ["…F_STA_HEADROOM record…"]},
    "interconnect": {"key": "interconnect", "value": 100.0, "state": "PASS",        "features": ["…"]},
    "area":         {"key": "area",         "value": 100.0, "state": "PASS",        "features": ["…F_PLAN_DENSITY…"]},
    "power":        {"key": "power",        "value": null,  "state": "UNKNOWN",     "features": ["…F_PWR_LEAK_FRAC…"]},
    "robustness":   {"key": "robustness",   "value": 50.0,  "state": "FAIL",        "features": ["…"]}
  },
  "scalar_summary": {"score": 82.94, "status": "YELLOW", "profile": "balanced", "coverage": 0.85, "band_provisional": true,
                     "weights": {"timing": 0.30, "interconnect": 0.25, "area": 0.15,
                                 "power": 0.15, "robustness": 0.15}},
  "diagnoses": ["…diagnosis records per §7…"],
  "inflation": {"i_place": 1.2127, "i_route": null, "i_total": null,
                "congestion_severity": 0.0, "compatibility_status": "INCOMPATIBLE"},
  "power": {"total_uw": null, "budget_uw": null, "source_path": null,
            "source_kind": null, "corner": null},
  "flow_steps": {"synthesis": "Success", "post_floorplan": "Success", "placement": "Success",
                 "cts": "Success", "routing": "Success", "drc": "Success",
                 "lvs": "Success", "rcx": "Success", "sta": "Success",
                 "harden": "Success"},
  "config_warnings": []
}
```

Field quick reference: `feasibility` (gates), `evidence`, `qor_record` (five dimensions + feature detail), `scalar_summary` (score/status/weights), `diagnoses` (diagnoses + interventions), `inflation` (decomposition + compatibility), `supplementary_features` (published-only observability features, never scored), `power` (observation + source), `flow_steps` (step-state snapshot at write time), `config_warnings` (parameter-degradation warnings).

| Workspace report | Snapshot extension (schemaVersion 1) | Meaning |
|---|---|---|
| `scalar_summary.score`, `.status` | `score`, `scalarStatus` | Final feasibility-gated result |
| `interim_summary.score`, `.status` | `interimScore`, `interimStatus` | Optional projection when signoff is unverified and at least one dimension is evaluable |
| `calibration_preset` | `calibrationPreset` | Optional threshold preset used for this run |

### 10.2 How ECOS Studio consumes it (hard-cut semantics)

- Studio **never re-scores**: scores, statuses, and gates come only from `home/qor_report.json` (validated for `schema_version: 3` and either supported scoring engine (§11)).
- The Engineering Snapshot follows the same rule: its `qorAssessment` section is data-only (validated metric records + Success-step summaries); scores reach the Snapshot exclusively through `qorSnapshotExtension`, projected from the workspace scorer. The legacy Snapshot scorer (`engine/qor_scoring.py`) has been removed.
- **Staleness detection**: when the report's embedded `flow_steps` snapshot disagrees with the current `home/flow.json` (e.g., artifacts changed after the report was written), the report is treated as absent → **NOT_RATED** — prefer no score over a wrong score. Rerunning any step restores it.
- Per-step metric detail, cross-workspace metric comparison, trend, and regression detection still read the per-step `qor_metrics.json`; they are pure data display and never produce scores.

## 11. QoR V5 incremental contract

Workspace reports retain `schema_version: 3` and `scoring_engine: "qor-v4"`. Readers accept `qor-v3` and `qor-v4`. V5 fields are optional. The snapshot's `qorSnapshotExtension` still uses `schemaVersion: 1`. Compare like profiles, presets and priors.

### 11.1 Triage and evidence

- A blocking failure keeps `feasibility.status` at `PHYSICAL_FAIL` and the final score at zero. `feasibility.verdict` distinguishes `TIMING_FAIL` for timing alone. `failure_domain` is `none`, `timing_only`, `physical_only`, `physical_and_timing` or `artifacts_only`. `closure_gap` summarizes remaining violations. When dimensions are available, `quality_potential_summary` shows progress under a veto. See §4 for `interim_summary` and band caps.
- `default` and `ics55_9t` use the ICS55 9T thresholds in §3. For synthetic or exploratory EMIR or supply power coverage below 95%, robustness excludes IR and renormalizes the remaining weights. Relative `qor_agent_priors_path` or `ECC_AGENT_PRIORS_PATH` paths resolve against the workspace. Only `exact` or `compatible` fingerprints activate external priors. Check `priors_source` for provenance.
- Without a budget or baseline, power stays UNKNOWN. With sufficient data, `power.normalized_uw_per_mhz_kgate` divides total µW by target MHz and synthesis cell count in thousands. `power.advisory_band` gives context independently of scoring.
- `critical_path_anatomy` reports the worst setup path, switching to hold when only hold fails. Both delay shares are percentages on a 0–100 scale. `stage_trajectory` tracks changes across stages. Before routing, `WATCH` indicates risk and `pre_route_early_warning.automatic_stop` is `false`. A legacy `PRUNE` label does not authorize automatic termination. Once routing succeeds or post-route evidence exists, `pre_route_early_warning` returns `triggered=false`, severity `NONE` and no reasons. Check actual routing violations, layer-assignment overflow, wirelength inflation and DRC/LVS before attributing a setup miss to congestion.

### 11.2 Priorities, prescriptions and comparison

Diagnoses sort by `priority_tier`, descending severity and diagnosis ID. A failed slack gate absorbs the matching NVP diagnosis. The order is P0 infeasible area or early placement failure, P1 physical defects (DRC, LVS, antenna, LEC, missing artifacts or routing congestion), P2 hold, P3 **blocking** electrical violations, P4 setup or frequency shortfall, P5 advisory DRV and area, power or robustness tuning, then P6 excess timing margin. Today's transition, capacitance and fanout gates are advisory. Recheck fanout, setup and hold after sizing.

Setup hypotheses cover I/O constraints, congestion, hold repair overhead, slew, logic depth and residual timing shortfall. For `setup.io_constraints`, check clocks and external delays against the interface specification and repeat STA. Keep agreed constraints fixed. This advice carries no parameter patch or rerun command.

Review `prescriptions` and their guardrails before trying a change. When both a patch and a rerun step exist, set `PROJECT`, `WORKSPACE` and a new `CANDIDATE`. The generated command forks from the indicated step, applies `ecc param apply --set` to the candidate, then runs `ecc run --resume`. Creation-time `ecc run --set` overrides cannot be used on a resumed workspace.

`ecc report qor --compare BASELINE --json` accepts a workspace name or path and writes no files by default. Omit `--json` to append the comparison to the default text report. Use `-o comparison.md` for a Markdown verdict and closure gap table. The first JSON record contains `qor`, `compare_verdict` and `delta` with feasibility, final and potential scores, dimension and metric changes (current minus baseline), improvements and regressions. Missing operands leave the difference null.

## 12. Troubleshooting

- For NOT_RATED, check report freshness, the feasibility gates (§5), and whether any dimension has measurements. Rerun the affected step to refresh its evidence.
- For an unexpectedly low band, inspect the minimum dimension and coverage before examining the weighted mean (§4).
- For unknown power quality, check total power, the budget and the optional baseline (§3.4).

## 13. Automated experiments and evidence boundaries

This section targets automation agents and batch experiments; it sets the rules for recording and comparing QoR results.

Keep the baseline, every candidate, and the final revalidation as separate results, and record for each one the raw metrics, compatibility state, tool/PDK versions, parameter overrides, seed, resource usage, and why the run stopped. Missing metrics, `UNKNOWN` or `NOT_RATED` states, and results measured under different conditions must never be filled in with zero. Never raise a score by dropping corners, relaxing constraints, lowering the frequency, or skipping verification. The winning configuration must carry its creation-time `--set` overrides and pass a full revalidation in a fresh workspace.

QoR score, feasibility gates, evidence completeness, and export readiness are four separate conclusions. A blocker reported by `signoff inspect` outranks the score, and export-ready does not mean foundry tapeout signoff. When power data is missing, say so and explain why — never pass off a static estimate or a number from a different corner as a comparable result.
