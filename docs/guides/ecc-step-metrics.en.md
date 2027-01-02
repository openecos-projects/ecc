# ECC step metrics reference

Use the 22 candidate steps in the [RTL-to-GDS flow](../../chipcompiler/rtl2gds/builder.py) to find a metric. Section numbers show chain order. Partial flows, no-clock mode, skips and inserted `lec@<step>` checks can change workspace numbering. Look up `steps[].name`, `state` and `directory` in `home/flow.json` before opening a step directory. No-clock mode skips the steps in sections 5, 7, 8, 9 and 11.

## Trace a result to its source

Run these commands from the parent of the example project `gcd`. Substitute your project, workspace and step names. `ecc report step` reads existing artifacts without refreshing them.

```bash
ecc report step --project gcd --workspace default --plain
ecc report step placement --project gcd --workspace default --section analysis --json
ecc report step routing --project gcd --workspace default --section feature --plain
ecc report step sta --project gcd --workspace default --section checklist --plain
```

1. Check that the step succeeded. A failed or invalidated run may leave older files. Missing measurements, absent files, invalid data and inapplicable results can produce an omitted field or `null`. Only interpret a measured zero as zero.
2. Find `metrics[].id` in the step's `analysis/qor_metrics.json` and read `value`, `unit`, `corner` and `rating`. Resolve `source.path` relative to the step directory, follow `source.selector`, then check transformations such as `aggregation` and `scale_to_um`. DB, step file and placement map below refer to `feature/<step>.db.json`, `feature/<step>.step.json` and `feature/placement.map.json`.
3. Records whose `analysis_group` ends in `_phase_results` track trends only. A separate metric can gate the same fact. In `details[]`, each `phase_table` shows up to 32 rows. Check `summary.total`, `summary.truncated` and `feature_source`. The source summary may already be bounded.
4. Inspect `missing_metrics`, `quality_status` and `gates` in `analysis/qor_summary.json` and checks in `checklist.json`. Workspace scoring lives in `home/qor_report.json`. LEC has an independent verdict in section 17. See the [QoR reference](ecc-qor-ref.en.md) and [user guide](ecc-user-guide.en.md).

## Metrics shared across steps

Availability depends on the step's artifacts. Lengths use µm, areas use µm², counts use count, and flags use 1 or 0. Multiply `ratio` by 100 for percent. Fields in `%` already use percent. Die and core utilization, effective standard-cell utilization (effective placement density) and both physical occupancy metrics use `ratio`. Use the DB from the same step. Check design inputs, libraries, constraints, corners and activity assumptions before comparing workspaces.

| Metric ID | Interpretation |
|---|---|
| `runtime_seconds`<br>`peak_memory_mb` | Elapsed seconds and peak memory in MB from `run` in the step file. |
| `die_area`<br>`core_area`<br>`die_width`<br>`die_height` | Die outline area, core area clipped to the die, and die bounding width and height. A bounding rectangle can overstate die area. |
| `die_utilization`<br>`core_utilization` | DB `die_usage` and `core_usage`. Divide the sum of eligible logic and macro master areas by die and core area respectively. Physical-only instances, I/O pads and fillers are excluded. Compare these measurements with the planning target separately. |
| `effective_std_cell_utilization` | DB `std_cell_utilization`. Standard-cell demand, including unplaced logical cells, divided by usable row area. Unavailable with unplaced macros or no positive capacity. |
| `die_physical_occupancy`<br>`core_physical_occupancy` | Union of placed, fixed and COVER footprints clipped to each region and divided by its area. Includes pads and fillers. Overlap counts once. Blockages and halos alone contribute no footprint. |
| `instance_count`<br>`instance_area`<br>`net_count`<br>`io_pin_count` | DB instance count, total instance area, net count and I/O pin count. Total area can include physical cells and overlaps. Use the dedicated utilization fields. |
| `macro_count`<br>`macro_area`<br>`std_cell_count`<br>`std_cell_area`<br>`clock_count`<br>`clock_area`<br>`io_pad_count`<br>`io_pad_area` | Counts and areas for DB `Instances` groups macros, logic, clock and I/O pads. Groups can overlap. `clock_count` counts instances while `cts_clock_count` in section 9 counts clocks. |

**Rows and geometry.** `row_area` is the union of row sites inside the core. `usable_row_area` subtracts hard blockages, macro bodies and hard halos, and fixed nonlogical instances except removable core spacers. Soft and partial blockages do not reduce capacity. `overlap_excess_area` subtracts the union from summed placed areas, so a triple overlap contributes twice. `outside_die_area` measures the union outside the die.

**Actions and outcomes.** Sections 5, 7, 8, 10 and 11 use `/actions` in the step file. ECC matches instance names between input and output DEF files with the same design and DBU. Additions and removals count names unique to each side. Master changes count matched names only. Fixed placement changes compare status, coordinates and orientation for matched inputs marked FIXED or COVER. Check `reason` for missing or incomplete DEF pairs. Accepted optimizer actions can differ from final DEF changes.

## 1. `synthesis` · Yosys

Start with `design` in `feature/synthesis_stat.json` to establish the mapped design size. If area is missing, check library mapping and the statistics fields. Post-synthesis power fields support existing summaries and may be absent from a normal synthesis run.

| Metric ID | Interpretation |
|---|---|
| `synthesis_cell_count`<br>`synthesis_cell_area`<br>`synthesis_wire_count`<br>`synthesis_port_count` | From `num_cells`, `area`, `num_wires` and `num_port_bits`. Ports count bits. Wire count says nothing about routed length. Cell area uses the library statistic reported in µm². |
| `synthesis_power_internal_uw`<br>`synthesis_power_switching_uw`<br>`synthesis_power_dynamic_uw`<br>`synthesis_power_leakage_uw` | Optional internal, switching, dynamic and leakage power in µW from `feature/post_synthesis/power_summary.json`. Treat values without routed parasitics as early estimates. |

## 2. `pre_floorplan` · ECC

Check initial core dimensions and row capacity, then identify objects still awaiting placement.

| Metric ID | Interpretation |
|---|---|
| `pre_floorplan_core_bounding_width`<br>`pre_floorplan_core_bounding_height`<br>`pre_floorplan_unplaced_macros` | DB core bounding width and height and number of unplaced macros. Unplaced macros limit capacity reporting. |
| `pre_floorplan_row_area`<br>`pre_floorplan_usable_row_area`<br>`pre_floorplan_std_cell_demand_area`<br>`pre_floorplan_unplaced_io_pins` | DB row area, usable row area, standard-cell demand area and unplaced I/O pins. Check whether demand exceeds capacity. |

## 3. `macro_placement` · DreamPlace

Check that all macros fit inside the core and distinguish body overlap from clearance issues.

| Metric ID | Interpretation |
|---|---|
| `macro_placement_placed_macros`<br>`macro_placement_unplaced_macros` | Placed and unplaced macro counts in the DB. The three geometry checks below are omitted if no macro is placed. |
| `macro_placement_macro_overlap_pairs`<br>`macro_placement_macro_halo_conflicts`<br>`macro_placement_macro_outside_core_area` | Overlapping body pairs, disjoint body pairs intruding into a hard halo, and union area outside the core. Edge contact or halo-only overlap does not count as a conflict. |

## 4. `post_floorplan` · ECC

Recheck capacity after macro and pin planning. Compare demand with section 2 and conflicts with section 3.

| Metric ID | Interpretation |
|---|---|
| `post_floorplan_row_area`<br>`post_floorplan_usable_row_area`<br>`post_floorplan_std_cell_demand_area`<br>`post_floorplan_unplaced_io_pins` | DB row area, usable row area, standard-cell demand area and unplaced I/O pins. Check whether demand exceeds capacity. |
| `post_floorplan_placed_macros`<br>`post_floorplan_unplaced_macros` | Placed and unplaced macro counts in the DB. The three geometry checks below are omitted if no macro is placed. |
| `post_floorplan_macro_overlap_pairs`<br>`post_floorplan_macro_halo_conflicts`<br>`post_floorplan_macro_outside_core_area` | Overlapping body pairs, disjoint body pairs intruding into a hard halo, and union area outside the core. Edge contact or halo-only overlap does not count as a conflict. |

## 5. `preplace` · Sizer

Use DEF differences to quantify changes before placement. Action counts alone cannot establish timing improvement.

| Metric ID | Interpretation |
|---|---|
| `preplace_matched_instances`<br>`preplace_added_instances`<br>`preplace_removed_instances`<br>`preplace_changed_masters`<br>`preplace_fixed_placement_changes` | Matched, added, removed, remastered and changed fixed placements, respectively. Investigate unexpected removals and fixed changes first. |
| `preplace_sizer_before_slew_violating_pins`<br>`preplace_sizer_after_slew_violating_pins` | When Sizer rewrites its slew reports, read the violating pin counts before and after optimization from `/sizer`. This step does not collect inserted hold buffers. |

## 6. `placement` · DreamPlace

Read estimates from `Wirelength` and `Congestion` in the placement map alongside this step's DB geometry checks.

| Metric ID | Interpretation |
|---|---|
| `place_hpwl`<br>`place_grwl`<br>`place_flute_wirelength` | Half-perimeter, global-routing and FLUTE wirelength estimates. Use this stage's scale. For example, 20,000 DBU ÷ 2,000 DBU/µm = 10 µm. |
| `place_congestion_egr_overflow_total`<br>`place_congestion_egr_overflow_max` | Total and peak early global routing overflow from `overflow.total.union` and `overflow.max.union`. A persistent peak can reveal a local bottleneck despite a falling total. |
| `place_rudy_utilization_max`<br>`place_lutrudy_utilization_max` | Peak RUDY and LUT-RUDY demand ratios from `max.union`. They can exceed 1. See `place_map_metrics`. |
| `placement_unplaced_std_cells`<br>`placement_overlap_excess_area`<br>`placement_outside_die_area` | DB unplaced standard cells, excess overlap area and area outside the die. Check locations and placement legality if any are nonzero. |

Use `unit=um` directly. For `unit=dbu` or a legacy map without a unit, use `dbu_per_micron` from the map. Only if that field is absent may the same step's `Design Layout.design_dbu` supply the scale. Invalid, missing or conflicting scales leave the length unknown.

## 7. `diff_opt` · DreamPlace

Skipped by default. Read the terminal result in `data/diff_opt/diff_opt_summary.json` and `/actions` in the step file.

| Metric ID | Interpretation |
|---|---|
| `diff_opt_terminal_legal`<br>`diff_opt_buffer_commit_skipped` | Flags for a legal terminal result and a skipped buffer commit. A skip does not establish zero requests or acceptances. An absent flag is unknown. |
| `diff_opt_buffer_actions_requested`<br>`diff_opt_buffer_actions_accepted` | Requested and accepted buffer actions require a successful terminal report, `legal=true` and an `accepted` commit. Counts must be nonnegative integers with acceptances at most equal to requests. |
| `diff_opt_matched_instances`<br>`diff_opt_added_instances`<br>`diff_opt_removed_instances`<br>`diff_opt_changed_masters`<br>`diff_opt_fixed_placement_changes` | Matched, added, removed, remastered and changed fixed placements, respectively. Investigate unexpected removals and fixed changes first. |

## 8. `diff_sizing` · DreamPlace

Compare `sizing_commit` in `data/diff_sizing/diff_sizing_summary.json` with the final DEF to check sizing changes.

| Metric ID | Interpretation |
|---|---|
| `diff_sizing_requested_count`<br>`diff_sizing_accepted_count` | Requested and accepted sizing actions on a successful commit. Accepted actions cannot exceed requests. |
| `diff_sizing_matched_instances`<br>`diff_sizing_added_instances`<br>`diff_sizing_removed_instances`<br>`diff_sizing_changed_masters`<br>`diff_sizing_fixed_placement_changes` | Matched, added, removed, remastered and changed fixed placements, respectively. Investigate unexpected removals and fixed changes first. |

## 9. `cts` · ECC

Read `/cts` in the step file. Skew, latency, clock counts, unmet targets and the clock table require `timing_quality.availability=available`. The `cts_clocks` table gives clock names, sink counts, target, initial and optimized skew, maximum insertion latency and target status.

| Metric ID | Interpretation |
|---|---|
| `cts_buffer_count`<br>`cts_buffer_area`<br>`clock_path_max_buffer`<br>`clock_path_min_buffer`<br>`cts_clock_tree_max_level` | Buffer count and area, maximum and minimum buffers along clock paths and maximum tree level. Buffer-count imbalance is a structural clue only. |
| `clock_wirelength`<br>`cts_clock_wirelength_max` | Total and maximum clock wirelength converted to µm using this step's DBU. |
| `cts_worst_optimized_skew_ns`<br>`cts_worst_max_insertion_latency_ns` | Worst optimized skew and maximum insertion latency across clocks in ns. |
| `cts_clock_count`<br>`cts_target_unmet_count`<br>`cts_skew_target_unmet_count` | Clocks in the timing summary, clocks missing the skew target and the existing QoR metric for the same misses. Do not add the last two. |

## 10. `legalization` · DreamPlace

Check residual geometry and movement cost together. Area checks cannot prove site alignment, orientation or compliance with every process rule.

| Metric ID | Interpretation |
|---|---|
| `legalization_unplaced_std_cells`<br>`legalization_overlap_excess_area`<br>`legalization_outside_die_area` | DB unplaced standard cells, excess overlap area and area outside the die. Check locations and placement legality if any are nonzero. |
| `legalization_std_cell_blocked_area`<br>`legalization_std_cell_outside_core_area`<br>`legalization_std_cell_off_row_area`<br>`legalization_unplaced_macros` | Standard-cell union inside blocked core regions, outside the core and inside the core off row sites, plus unplaced macro count. Blocked regions include hard blockages, macro bodies and hard halos, and fixed nonlogical instances except removable core spacers. The area checks can overlap. |
| `legalization_displacement_samples`<br>`legalization_displacement_p95_um`<br>`legalization_displacement_max_um` | Matched instances marked PLACED in both DEF files, P95 and maximum Manhattan displacement. Convert the sum of absolute coordinate differences to µm. Take rank ⌈0.95 × sample count⌉ in ascending order. No samples means no distances. |
| `legalization_matched_instances`<br>`legalization_added_instances`<br>`legalization_removed_instances`<br>`legalization_changed_masters`<br>`legalization_fixed_placement_changes` | Matched, added, removed, remastered and changed fixed placements, respectively. Investigate unexpected removals and fixed changes first. |

## 11. `timing_optimization` · Sizer

Inspect optimizer repairs and then the final placement. Assess timing gains with STA under matching constraints and corners.

| Metric ID | Interpretation |
|---|---|
| `timing_optimization_sizer_before_slew_violating_pins`<br>`timing_optimization_sizer_after_slew_violating_pins`<br>`timing_optimization_sizer_hold_buffers_inserted` | Step file `/sizer`. Pins violating maximum transition before and after optimization, plus explicitly reported hold buffers inserted. These come from Sizer before final legalization and this run's log. Unverifiable counts are omitted. |
| `timing_optimization_matched_instances`<br>`timing_optimization_added_instances`<br>`timing_optimization_removed_instances`<br>`timing_optimization_changed_masters`<br>`timing_optimization_fixed_placement_changes` | Matched, added, removed, remastered and changed fixed placements, respectively. Investigate unexpected removals and fixed changes first. |
| `timing_optimization_unplaced_std_cells`<br>`timing_optimization_overlap_excess_area`<br>`timing_optimization_outside_die_area` | DB unplaced standard cells, excess overlap area and area outside the die. Check locations and placement legality if any are nonzero. |

## 12. `routing` · ECC

Start with `/routing/stage_measured` in the step file, then inspect DB, layer assignment (LA), detailed routing (DR) and VR checks separately. See section 15 for independent DRC.

The router records measurement flags for `PA`, `SA`, `PR`, `LA`, `SR`, `TA`, `DR` and `VR`. The current format uses `null` for unmeasured stages. Without a committed iteration, `DR_samples` provides diagnostic history only. See `route_layer_metrics` for LA and DR layer statistics.

| Metric ID | Interpretation |
|---|---|
| `route_wirelength`<br>`route_via_count` | Wirelength and via count from DB `Nets`. DB lengths use µm. DR and VR lengths require an absent `wirelength_unit` or `um`. Do not divide again by DBU. |
| `route_la_total_demand`<br>`route_la_total_overflow` | LA demand and overflow totals. An explicit `LA=false` removes both from expected metrics. Legacy data requires a nonempty demand or overflow map or a positive total. |
| `routing_committed_dr_iter`<br>`routing_active_nets_connected` | Committed DR iteration and iRT active-net connectivity flag. Only an explicit and uniquely matched commit yields the iteration metric. Match the iteration uniquely against `DR[].iter` instead of relying on array order. |
| `route_dr_total_violation_count`<br>`route_dr_total_patch_count`<br>`route_dr_total_wirelength`<br>`route_dr_total_via_count` | Violations, patches, length and vias in the selected iteration. `routing_dr_hotspots` lists layers with positive violation counts in descending order. |
| `routing_vr_among_net_total_violation_num`<br>`routing_vr_within_net_total_violation_num`<br>`routing_vr_total_wire_length`<br>`routing_vr_total_patch_num` | Inter-net violations, intra-net violations, length and patch count when `VR=true`. Do not sum DR, VR and DRC violations. |

Only legacy reports lacking both `stage_measured` and `committed_dr_iter` may fall back to the largest iteration, and only with distinct nonnegative integer IDs throughout. `source.selection=legacy_max_iteration` marks a medium-confidence inference. Missing or ambiguous iteration evidence cannot establish a clean result.

## 13. `filler` · ECC

Distinguish the last iMJ filler insertion after antenna repair (`/filler` in the step file) from the DB at step completion.

| Metric ID | Interpretation |
|---|---|
| `filler_inserted_count`<br>`filler_inserted_area_um2` | Number and summed area of inserted instances. A net instance-count change between steps can include other edits. |
| `filler_unfilled_sites`<br>`filler_short_gaps` | Remaining sites and gaps shorter than the smallest available filler. Empty sites in short gaps already contribute to the first count. |
| `filler_filler_count`<br>`filler_filler_area` | Placed core spacers recognized by iDB and their union area inside the core. iMJ can use plain CORE cells with only power and ground pins even when the DB does not classify them as spacers. |
| `filler_uncovered_row_area`<br>`filler_overlap_excess_area`<br>`filler_outside_die_area` | Uncovered usable row area, excess overlap area and area outside the die. Cross-check `core_physical_occupancy` and DRC in section 15. |

## 14. `lvs` · ECC

Start with total violations and use connectivity and entity counts to locate discrepancies.

| Metric ID | Interpretation |
|---|---|
| `lvs_count` | Use explicit `violation_count` first, including the nested `/lvs` format. Only when absent may ECC use the length of a `violations` array with no truncation, sampling or incompleteness flags. An empty array cannot override an invalid explicit count. |
| `lvs_routing_open_count`<br>`lvs_routing_short_count` | Open and short counts from the Routing row in `connectivity`. `lvs_entity_counts` compares netlist and DEF entities. Subcounts may cover only part of LVS. |

## 15. `drc` · ECC

Check rule coverage and investigate hotspots by rule and layer. Check quality gates even after a successful run.

| Metric ID | Interpretation |
|---|---|
| `drc_count` | Total violations from `/drc/number` in the step file. See `drc_rule_layer_summary` and, when present, `analysis/qor_hotspots.json`. Zero applies only to the checks performed. |

## 16. `antenna_check` · ECC

This advisory check needs coverage context. Inspect `/antenna_check` in the step file before interpreting violations.

| Metric ID | Interpretation |
|---|---|
| `antenna_violation_count`<br>`antenna_signal_net_count`<br>`antenna_gate_pin_count` | Antenna violations, signal nets and pins with gate area data. |
| `antenna_check_pins_missing_antenna_info`<br>`antenna_check_partial_areas_dropped`<br>`antenna_check_skipped_segments`<br>`antenna_check_conductors_out_of_range` | Counts of pins missing antenna information, dropped partial areas, skipped segments and out-of-range conductors. With gaps, zero violations cannot establish full coverage. |

## 17. `post_route_lec` · LEC

Check equivalence between the synthesis reference and the committed backend netlist. Inserted `lec@synthesis` compares RTL and the mapped netlist. Later `lec@<step>` checks normally use the synthesis netlist as reference. The `synthesis_lec` preset runs synthesis followed by `lec@synthesis`.

Read `status` from `output/<design>_<step>_result.json`. Only `proven` establishes equivalence. Verify `golden_kind`, `golden_sha256` and `gate_sha256`. Kepler Formal also reports `proven`, `verdict`, `sat_result` and available port counts under `/lec` in the step file. Process exit codes, individual log lines and other steps' QoR scores cannot establish equivalence. This check does not require `analysis/qor_metrics.json`.

## 18. `rcx` · ECC

Verify the SPEF files and parsing results before reading corner parasitics.

| Metric ID | Interpretation |
|---|---|
| `rcx_spef_file_count`<br>`rcx_expected_corner_count`<br>`rcx_missing_corner_count`<br>`rcx_spef_parse_failure_count` | SPEF files, expected corners, missing corners and parse failures. An existing file may be unreadable. |
| `rcx_coverage_expected_count`<br>`rcx_coverage_available_count`<br>`rcx_coverage_missing_count`<br>`rcx_coverage_unparseable_count` | Expected, available, missing and unparseable corners from `signoff_metrics.coverage` in the step file. Inspect corner names and reasons in `rcx_corner_coverage`. |
| `rcx_worst_total_capacitance_ff`<br>`rcx_worst_coupling_capacitance_ff`<br>`rcx_worst_total_resistance_ohm` | Independent maxima of total capacitance, coupling capacitance (fF) and total resistance (Ω) across parsed corners. They can come from different corners. |
| `rcx_output_def_exists`<br>`rcx_output_gds_exists` | Presence flags for RCX output DEF and GDS. |

## 19. `sta` · ECC

Verify corner summaries under `feature/<STA corner>/<RC corner>/qor_summary.json`. Check each record's `corner` and inspect `analysis/sta_timing_issues.json` for path issues. See `sta_path_group_metrics` for path groups.

| Metric ID | Interpretation |
|---|---|
| `sta_corner_count`<br>`sta_expected_corner_count`<br>`sta_missing_corner_count` | Loaded summaries, expected summaries and their difference. The difference can include present but unparseable summaries. |
| `sta_coverage_expected_count`<br>`sta_coverage_available_count`<br>`sta_coverage_missing_count`<br>`sta_coverage_unparseable_count` | Expected, available, missing and unparseable corners from `signoff_metrics.coverage` in the step file. Inspect corner names and reasons in `sta_corner_coverage`. |
| `sta_setup_wns`<br>`sta_hold_wns`<br>`sta_setup_tns`<br>`sta_hold_tns` | Each is the minimum available value across corners in ns. Both wns IDs retain signed worst slack WS, including positive headroom. Scoring uses WNS = min(0, WS). TNS means total negative slack. |
| `sta_target_frequency_mhz`<br>`sta_frequency_mhz`<br>`sta_suggested_frequency_mhz` | Valid SDC target, minimum available corner frequency and the over-provision retarget suggestion in MHz. The suggestion is absent while setup slack stays inside the guard band. Check clock constraints before comparing. |
| `sta_setup_violation_count`<br>`sta_hold_violation_count`<br>`sta_max_transition_violation_count`<br>`sta_max_capacitance_violation_count`<br>`sta_max_fanout_violation_count` | Setup, hold, maximum transition, capacitance and fanout violations. Each total requires that counter in every configured corner. An object can count in several corners. |

## 20. `power_analysis` · ECC

Use `/power_summary` in the step file for this stage. Check voltage, clock frequency, RC corner and switching activity source. Default activity yields an estimate.

| Metric ID | Interpretation |
|---|---|
| `power_analysis_internal_uw`<br>`power_analysis_switching_uw`<br>`power_analysis_dynamic_uw`<br>`power_analysis_leakage_uw` | Internal, switching, dynamic and leakage power in µW. Dynamic power already includes internal and switching power. |
| `power_analysis_computed_total_uw`<br>`power_analysis_operating_voltage_v` | Computed total equals dynamic plus leakage in µW when both are valid. Operating voltage in V comes from the top-level `/operating_voltage_v` in the step file. |

## 21. `emir` · ECC

Inspect technology and coverage under `/emir` in the step file before interpreting voltage drop and electromigration. Results are advisory.

| Metric ID | Interpretation |
|---|---|
| `emir_technology_is_synthetic`<br>`emir_exploratory` | Synthetic technology and exploratory-mode flags. Either flag disqualifies the result as process signoff evidence. |
| `emir_ir_drop_ratio` | Maximum of relative supply drop and normalized ground bounce, bounded to 0–1. Ground bounce uses the lowest positive nominal supply sampled. |
| `emir_em_violation_count`<br>`emir_em_applicable`<br>`emir_em_evaluated`<br>`emir_em_coverage_percent` | EM violations among evaluated objects, applicable and evaluated counts and evaluation coverage (%). No evaluated objects means no violation total. No applicable objects means no coverage percentage. |
| `emir_em_no_rule`<br>`emir_em_invalid_input`<br>`emir_em_excluded` | Objects without a rule, with invalid inputs or excluded. Check that rules and inputs support the conclusion. |
| `emir_pg_unmapped_power_current_a`<br>`emir_pg_unmapped_ground_current_a`<br>`emir_pg_supplies_without_both_contacts`<br>`emir_pg_coverage_percent` | Unmapped power and ground current (A), supplies lacking both required contacts and analyzed power-side watts as a percentage of explicit supply watts. The denominator must be positive. |

For `emir_worst_rails`, take the largest absolute voltage deviation per net, then keep up to 32 entries in descending mV order. Locate them by `net`, `x_um`, `y_um` and `layer`. The first row need not have the largest relative drop.

## 22. `harden` · ECC

Check deliverable views, then review upstream signoff results and the workspace checklist.

| Metric ID | Interpretation |
|---|---|
| `harden_gds_exists`<br>`harden_lef_exists`<br>`harden_lib_exists`<br>`harden_artifact_missing_count` | Presence of GDS, LEF and Liberty files and number of missing view types. |
| `harden_gds_readable`<br>`harden_lef_readable`<br>`harden_lib_readable` | Whether at least one byte can be read. Unresolved or ambiguous paths can omit a flag. Verify top names, pins and agreement across layout and timing views separately. |

## Example: why did utilization stay constant after filling?

These measurements come from one GCD run on ICS55 with a 40% target core utilization. The percentages below convert measured ratios for display. They do not set acceptance thresholds for other designs.

| Metric | `routing` | `filler` |
|---|---:|---:|
| `die_utilization` | 39.52% | 39.52% |
| `core_utilization` | 45.41% | 45.41% |
| `effective_std_cell_utilization` | 51.32% | 51.32% |
| `core_physical_occupancy` | 56.92% | 100.00% |

iMJ inserted 579 instances totaling 1,331.64 µm² with zero remaining sites. Filling consumed free space while logical area and usable row capacity stayed constant. Compare this measured zero with `/routing/stage_measured/LA` in `routing.step.json`. It was false in this run, so LA overflow is absent and cannot be read as zero.

For implementation details see [base metric mappings](../../chipcompiler/tools/ecc/metrics.py), [stage metrics and details](../../chipcompiler/tools/ecc/phase_metrics.py), [iteration and source selection](../../chipcompiler/tools/ecc/feature_evidence.py) and [DEF differences](../../chipcompiler/tools/ecc/phase_actions.py).
