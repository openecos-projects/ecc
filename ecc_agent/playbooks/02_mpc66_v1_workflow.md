# Validate an mpc66-v1 design

Start with the project selected for the macro and verify the adapter binding.

## Verify metadata and RTL

1. Read `ecc_project_info` and inspect the MPC record.
2. Call `ecc_mpc_validate` and resolve each reported issue.
3. In local mode, supply `rtl` if the top module is in a separate source.
4. Check that `macro.json` or `macro.json.in` identifies the expected top and UID.
5. If available, run `ecc_fe_check` for frontend validation.

The interface has five signal ports.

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
