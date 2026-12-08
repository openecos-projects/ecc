# RTL simulation and waveform inspection

1. Use `ecc_file_list` with a source path prefix or a case-insensitive search.
   Read the matching source and testbench lines with `ecc_file_read`.
2. With workspace-write policy, use `ecc_file_patch` for a targeted edit.
   Pass the exact source as `oldText` with its replacement as `newText`.
   For a full-file rewrite, supply `content` alone. Check the changed lines before simulation.
   Run `ecc_fastcheck` on candidate `overrides` for sub-second slang/verilator syntax and lint feedback.
   Preview with `ecc_file_patch(dryRun=true)`, then apply the reviewed diff with its `baseSha256`.
3. Call `ecc_sim_run` with candidate policy, a testbench path, and the optional
   testbench module name as `topModule`. Omit `projectId` locally. Omit
   `rtlFiles` to discover sources under `rtl/`. If supplying paths explicitly,
   list design RTL sources only. Do **not** duplicate `testbench` in `rtlFiles`.
   For example, use `{"rtlFiles":["rtl/counter.v"],"testbench":"rtl/tb.v"}`
   when those paths match the project. Local Icarus runs trusted sources under
   `.ecc-agent-sim/` with the MCP user's permissions.
   Have the testbench write its waveform with a relative `$dumpfile` path.
4. Inspect the run status and diagnostics. Use `action: "detail"` with the
   simulation ID to read the saved output. For a dumped waveform call
   `ecc_waveform_inspect` with the `simId` returned by `ecc_sim_run`. Filter
   `signals` to the relevant names and start with `maxSignals=4` and
   `maxTransitions=32`. Set a time range in VCD ticks. Use `focusAnomalies` to show X or Z
   values first and check whether they are expected during reset.
5. Once simulation passes and relevant waveforms match expectations, carry the
   verified RTL and constraints into a synthesis candidate. Use
   `ecc_candidate_create` and `ecc_candidate_run` where a flow baseline exists.
   Review synthesis and place-and-route results with `ecc_diagnose` and inspect
   failed steps with `ecc_read_log` using `errorsOnly` or `events`.

## Clockless (`flow.no_clock`) and Frontend Review Handoff

- For a combinational design without a clock port, enable `flow.no_clock=true`.
  Set `design.frequency_mhz` for the virtual-clock input-to-output delay budget
  (100 MHz gives 10 ns). Expect CTS and clock-tree steps to be skipped.
- When `ecc_fe_check` is advertised locally, use `action="qor"` or
  `action="coverage"` for source-line findings or simulation coverage. Use
  `action="handoff"` to confirm `clock_port_source` before backend runs.
