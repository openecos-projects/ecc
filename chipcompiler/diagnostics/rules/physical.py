"""Physical-design diagnostics, restricted to the step that owns the evidence."""

from .patterns import Pattern

MACRO = "chip_viewer.macro_placement"
COORD = r"(?:.*?\(\s*(?P<x>-?\d+(?:\.\d+)?)[, ]+\s*(?P<y>-?\d+(?:\.\d+)?)\s*\))?"
SITE = r"(?:.*?instance\s+['\x22]?(?P<instance>[\w./-]+))?"
FLOORPLAN = (
    Pattern(
        "floorplan.macro_lef_missing",
        r"(?:master|macro) ['\x22]?(?P<master>[\w.-]+)['\x22]?.*?(?:not"
        r" found in (?:the )?LEF|missing LEF|has no LEF)",
        target="resource_manager",
    ),
    Pattern(
        "floorplan.geometry_invalid",
        r"(?:die area|core area|utilization|row site|site"
        r" height).*(?:invalid|exceeds|outside|too small|not found|incompatible)",
    ),
)
MACRO_PLACEMENT = (
    Pattern(
        "macro.manual_placement_required",
        r"Manual macro placement is required",
        "macro_placement",
        MACRO,
    ),
    Pattern(
        "macro.placement_invalid",
        r"macro .*(?:overlap|out.of.bounds|outside (?:the )?core|missing .*view)",
        target=MACRO,
    ),
)
POST = (
    Pattern(
        "post_floorplan.macro_location_mismatch",
        r"(?:macro_location\.tcl.*(?:unknown|missing|not"
        r" found).*instance|(?:unknown|missing) macro instance.*macro_location\.tcl)",
        "macro_placement",
        MACRO,
    ),
    Pattern(
        "post_floorplan.pdn_error",
        r"(?:PDN|power (?:net|layer)).*(?:missing|not found|invalid|unknown|failed)",
    ),
)
SIZER = (
    Pattern(
        "sizer.whitespace_path",
        r"(?:path|filename).*(?:contains whitespace|spaces (?:are )?not supported)",
    ),
    Pattern(
        "sizer.liberty_or_sdc_error",
        r"(?:failed to (?:read|parse)|cannot open).*(?:liberty|\.lib\b|\.sdc\b)",
    ),
    Pattern("sizer.substage_failed", r"Sizer FF hold repair failed for step", substage="hold_opt"),
    Pattern("sizer.substage_failed", r"Sizer failed for step", substage="setup_opt"),
    Pattern(
        "sizer.substage_failed",
        r"(?P<substage>setup_opt|hold_opt|legaliz(?:e|ation)) (?:stage )?failed",
    ),
)
PLACEOPT = (
    Pattern(
        "placeopt.cli_or_config_error",
        r"ecc-placeopt:\s*(?:error|unknown (?:option|mode)|missing required)",
    ),
    Pattern(
        "placeopt.dr_failed",
        r"\[iECO-DR\].*(?:failed|abort|error)",
    ),
    Pattern(
        "placeopt.flow_failed",
        r"ecc-placeopt failed for step .*failure_reason=",
    ),
)
UTILIZATION_OVERFLOW = (
    Pattern(
        "placement.area_or_density_infeasible",
        r"utilization\s+(?P<utilization_pct>\d+(?:\.\d+)?)%\s+is\s+larger\s+than\s+the\s+"
        r"(?P<limit_pct>\d+(?:\.\d+)?)%\s+limit"
        r"|\[ERROR DPL-0038\]\s+Utilization greater than 100%, impossible to legalize",
        "pre_floorplan",
        fork=True,
    ),
)
PLACEMENT = (
    Pattern(
        "placement.area_or_density_infeasible",
        r"insufficient placeable area|overflow diverg(?:ed|ence)"
        r"|macro blockage.*(?:infeasible|exceeds)|cell area exceeds (?:available|placeable) area",
        fork=True,
    ),
)
LEGAL = (
    Pattern(
        "legalization.overlap_or_fixed_conflict",
        r"(?:overlap|conflict).*fixed macro" + SITE + COORD,
        "macro_placement",
        MACRO,
    ),
    Pattern(
        "legalization.overlap_or_fixed_conflict",
        r"(?:legality check failed|(?:standard.cell|instance) overlap)" + SITE + COORD,
        "placement",
    ),
)
CTS = (
    Pattern(
        "cts.buffer_or_layer_invalid",
        r"(?:CTS buffer|clock buffer|routing layer (?:range)?).*(?:not"
        r" found|missing|invalid|disabled)",
    ),
    Pattern(
        "cts.clock_unbound_or_no_sinks",
        r"clock (?:port|net).*not found|\b0 clock sinks\b|clock sinks=0\b",
    ),
)
ROUTING = (
    Pattern(
        "routing.layer_or_via_invalid",
        r"(?:routing layer|via master|via definition).*(?:invalid"
        r"|not found|missing)|Configured routing range .* is absent",
    ),
    Pattern(
        "routing.congestion_or_unrouted",
        r"(?P<unrouted_nets>[1-9]\d*) unrouted nets\b(?:.*?layer[ =](?P<layer>\w+))?" + COORD,
        target="chip_viewer.coords",
    ),
    Pattern(
        "routing.congestion_or_unrouted",
        r"(?:pin access failed|congestion hotspot)(?:.*?layer[ =](?P<layer>\w+))?" + COORD,
        target="chip_viewer.coords",
    ),
)
FILLER = (
    Pattern(
        "filler.master_or_gap_failed",
        r"filler master.*(?:missing|not found)|unfillable gap|cannot fill gap",
    ),
)
SYNTHESIS = (
    Pattern(
        "synthesis.include_missing",
        r"(?:can.t open include file|include file .*not found"
        r"|undefined (?:macro|define)|unimplemented compiler directive or undefined macro).*",
    ),
    Pattern(
        "synthesis.liberty_error",
        r"(?:failed to (?:read|map)|cannot open|can.t open).*(?:liberty"
        r"|\.lib\b)|(?:liberty|dfflibmap).*mapping failed",
    ),
)
