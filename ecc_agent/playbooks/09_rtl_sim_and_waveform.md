# RTL simulation and waveform inspection

1. Use `ecc_file_list` with a source path prefix or a case-insensitive search.
   Read the matching source and testbench lines with `ecc_file_read`.
2. With workspace-write policy, use `ecc_file_patch` for a targeted edit.
   Pass the exact source as `oldText` or provide the complete replacement as
   `content`. Check the changed lines before simulation.
3. Call `ecc_sim_run` with candidate policy, a testbench path, and the optional
   top module and timeout. Omit `rtlFiles` to discover Verilog and SystemVerilog
   under `rtl/`. In local mode, use trusted RTL and testbenches. Icarus runs in
   a dedicated directory under `.ecc-agent-sim/` with the MCP user's permissions.
   Have the testbench write its waveform with a relative `$dumpfile` path.
4. Inspect the run status and diagnostics. Use `action: "detail"` with the
   simulation ID to read the saved output. For a dumped waveform call
   `ecc_waveform_inspect` with that ID. Set signal name filters and a time range
   in VCD ticks. Use `focusAnomalies` to prioritize signals with X or Z values
   and check whether their first occurrence is expected during reset.
5. Once simulation passes and relevant waveforms match expectations, carry the
   verified RTL and constraints into a synthesis candidate. Use
   `ecc_candidate_create` and `ecc_candidate_run` where a flow baseline exists.
   Review synthesis and place-and-route results with `ecc_diagnose` and inspect
   failed steps with `ecc_read_log` using `errorsOnly` or `events`.
