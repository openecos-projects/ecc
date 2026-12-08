# Validate an mpc66-v1 design

Start with the project selected for the macro and verify the adapter binding.

## Verify metadata and RTL

1. In local stdio mode, call `ecc_mpc_validate` with `{}` first. It reads the
   active project's declaration. In cloud mode, pass the selected `projectId`
   from `ecc_list_projects` to validate the project's attached RTL.
2. Inspect the MPC record in `ecc_project_info` alongside the validation issues.
3. If local discovery missed the top, retry with its project-relative `rtl` path.
4. Check that `macro.json` or `macro.json.in` identifies the expected top and UID.
5. If available, run `ecc_fe_check` for frontend validation.
   Pre-check adapter `overrides` with `ecc_fastcheck` for sub-second slang/verilator syntax and lint feedback.
   Review the `ecc_file_patch` diff with `dryRun=true` and reuse its `baseSha256` to apply.

The top must expose exactly these five ports, with the names and directions shown.

- `clock` and `reset` are scalar inputs.
- `io_in` is an input with packed range `[65:0]`.
- `io_out` and `io_oe` are outputs with packed range `[65:0]`.
- The top has no overridable parameters.

## Exercise the IO behavior

- Test reset with known output data and safe output enables.
- Verify that the testbench releases each pin when the macro drives it.
- Exercise the intended clock start and stop behavior.
- Document which IO bits are used and the protocol on those bits.
- Check the signal netlist against the same interface after synthesis.

## Review the handoff

- Inspect timing constraints for the clock and external IO.
- Confirm the expected top and cell names before starting hardening.
- Keep the validation result with the workspace revision and RTL inputs.
- Review signoff evidence before packaging the macro for integration.
