# ECCDB replacement checks

A pair consists of two independent CLI runs of the same design. A successful flow records that the tools finished. A physical signoff pass covers the required gates in that profile. Neither proves interchangeability. Keep the individual gate results even when a different gate already blocks release.

## Reproduce a pair

1. Build the reference from the selected ECC main revision and **its pinned** ECC-Tools and DreamPlace. Build the candidate in isolation. Record full Git revisions, dirty patches, executable and library hashes, Python environment, tool versions, PDK version and file hashes, machine, seeds, thread counts and any resume point. Never relink a loaded library in place. Keep Kepler and Sizer fixed.
2. Create two fresh projects per case with the public CLI. Use each project's local `rtl/filelist.f`, relative paths inside that directory, the same clock and timing file, the same read-only PDK root and the same effective parameters. Include all RTL and headers below `rtl/`. Check for external includes separately. Run `ecc check` and `ecc run --preset rtl2gds --workspace bench` with identical overrides. Save the exact commands, exit status and logs. An interrupted run needs a separate clean repeat.
3. After workers exit, compare the two project roots. Pass **all expected cases** explicitly. The command is read-only and prints JSON. The ICS55 fixture expects nine distinct extraction outputs and thirteen timing corners. The checker invokes each executable for its own workspace.

```sh
python -m scripts.regression.database "$IDB_CLI" "$ECCDB_CLI" \
  "$BASE/projects" "$CANDIDATE/projects" gcd sha256 BM64 > comparison.json
python -m pytest -q test/regression/test_database.py
```

The checker hashes local inputs, compares flow and required subgates and checks the pre-floorplan backend evidence. It verifies post-route LEC netlist hashes. It records coverage, timing, violations, stage runtimes, memory and metric deltas. A lost pass, growing violation count, missing candidate metric or worsening failed margin is a regression signal. Run differences alone do not establish the cause. Both failures, incomplete coverage, synthetic EMIR technology and candidate-only improvements remain unresolved. Missing files, unexpected flow definitions, running jobs and CLI errors block acceptance. Exit zero requires every named case to pass the sampled checks. A sample pass does not certify the database.

Power-grid coverage uses the raw EMIR percentage. For the two floating-point values immediately adjacent to 100%, the checker reads the same step's `feature/emir.step.json`. It accepts rounding only when analyzed and total supply watts are identical and positive, incomplete watts are zero and `100 * analyzed / total` matches both the feature and metric percentages. Missing evidence blocks this exception. Unmapped currents and missing contacts must independently be zero.

## Determine the responsible layer

- First compare the same saved inputs. Normalize names and DBU, then compare die and row geometry, units, layers, vias, macros, orientations, IO, connectivity, PG, masks, obstructions, constraints and route topology after import, binary reload and LEF/DEF/Verilog export. Check missing or duplicated objects, malformed inputs, hierarchy, buses, escaped names, feedthroughs and genuine multiple drivers.
- For a timing difference, rerun the reference STA on the candidate DEF and SPEF, extract with the reference RCX on the same DEF and compare per-net parasitics. Re-route the same pre-route DEF, then move the comparison to CTS, placement and Sizer. Compare locations before and after each handoff. Check per-corner identities, path endpoints, clock constraints, WNS, TNS, electrical violations and coverage. Counted corners alone cannot establish the mapping.
- For physical differences, verify both final layouts independently using the same rule decks. Compare DRC markers and rule coverage, LVS opens and shorts, antenna layer coverage, macro pin data, EMIR rule coverage, IR limits, PG connectivity and post-route LEC. Hash the final layout, netlist, SPEF and reports. Confirm full rule and object coverage. Keep absent evidence unknown. Reproduce shared failures on unmodified main before attributing them to upstream.
- Repeat each pair with pinned inputs. Review area, wire length, via count, slack, runtime and peak memory distributions against the reference. Investigate changes beyond repeatability and record an approved tolerance per project before accepting them.

## Reproduce placement and Sizer differences

1. Check three representations of the same design. Export the current database, reopen its EDB and export again, then perform two consecutive DEF import and export cycles. Compare the ordered names in COMPONENTS, PINS and regular NETS separately from the by-name comparison of geometry, cell types and connectivity. Record pin order within each net as well as the endpoint set. Preserve escaped identifiers. Keep SPECIALNETS wildcard priority separate. After an edit, use the first export of the edited design as the new reference.
2. At post-floorplan, compare actual boundary tap intervals, both uncovered ends and interior edges around macros against the PDK spacing requirement. At placement initialization, match endpoint names, units, SDC output loads and rise and fall values for each corner. Include an asymmetric load, an explicit zero and an unloaded port. Check that Liberty input pin capacitance is counted exactly once.
3. For a Sizer discrepancy, freeze the setup DEF and Verilog, SDC, Liberty, LEF, thread settings and tool binaries. Feed the same setup output through both intermediate detailed placement paths. Check the resulting DEF before proceeding. Replay the first hold pass, record the electrical checks that trigger a repair, and retain all intermediate inputs and outputs through repair and the final hold pass.
4. To measure order sensitivity, use isolated copies of one intermediate DEF. Repeat the unchanged run, reorder only components, reorder only regular nets and reorder both. Verify that undoing the permutations restores the exact original bytes. Compare each output with the actual patched exporter. Record placement displacement and setup, hold and electrical violations at every handoff. Keep the normal repair policy enabled for acceptance.
5. Rerun fresh CLI projects and compare post-route multi-corner STA, DRC, LVS, LEC and both signoff profiles. Treat intermediate slack as diagnostic evidence only. Report any change of seed, parallelism, stage range or resume point.

## Release criteria beyond these samples

| Area | Required evidence |
| --- | --- |
| Coverage | Small designs, a design above 50k instances, macro and hierarchical designs, multiple clock domains and two production PDKs with independent rule decks. Repeat after a clean build. |
| Physical engines | Verify fixed and protected cells, routed clocks, generated clocks, obstacle and pin access, clock-tree legality, routing refinement, coupled RC, multicorner timing and real power and EMIR rules. An unsupported construct must give a diagnostic and leave the design unchanged. |
| Native editing | Exercise Chip Viewer through Electron IPC and CLI against the same project. Check route moves, vias, macro collisions, save, reopen, undo and redo. Compare incremental results with a full reload and independent DRC/LVS. Recheck LEC when connectivity changes. |
| Recovery | Inject stale snapshots, concurrent edits, PDK changes, missing artifacts, disk write errors and process interruption. Verify atomic rollback of EDB, DEF, GDS, metadata, reports, history and workspace revision. Reopen legacy projects safely. |
| Distribution | Verify clean source and packaged runs including workspace fork and resume. Validate linked libraries and submodule commits against the published lock. Demonstrate that the candidate needs no iDB runtime. |

Require every reference pass to remain a candidate pass, every discrepancy to have a reproducible disposition and all independent checks above to have evidence. Keep unresolved items visible in the release report. Never relax a rule to convert an unknown result into a pass.
