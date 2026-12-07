# Review DRC, LVS, and signoff readiness

Start from the workspace revision intended for export.

## Inspect completion and signoff

1. Call `ecc_workspace_status` for the target workspace.
2. Read the signoff report with `ecc_read_report` and `report=signoff`.
3. Identify the latest committed routing and physical verification steps.
4. Read the DRC and LVS step reports and the relevant logs.
5. Record the PDK, deck, top cell, and input artifact revisions.

## Triage DRC and LVS findings

- Group DRC findings by rule, layer, and physical region.
- Inspect repeatable hotspots and distinguish isolated violations.
- Check that LVS used the intended layout, source netlist, and cell mapping.
- Review opens, shorts, device mismatches, and missing cells separately.
- Verify any permitted waivers against the actual deck and run evidence.

## Make and validate a correction

- Fork from the first step whose outputs need to change.
- Keep the signoff decks and comparison conditions consistent.
- Rerun the failed checks together with any impacted timing or connectivity.
- Review final checker states and confirm the expected evidence is present.
- Inspect signoff again before using the CLI to export the handoff.

A signoff report can show blocked readiness even when the inspection command
succeeds. Review each blocked group and resolve or document the corresponding
evidence before exporting.
