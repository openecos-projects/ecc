"""Compact cloud runtime discovery for tool output."""


def _compact_design(design: object) -> object:
    if not isinstance(design, dict) or not isinstance(io_pins := design.get("io_pins"), dict):
        return design
    pin_list = io_pins.get("list")
    if not isinstance(pin_list, list) or len(pin_list) <= 10:
        return design
    sample_size = 8
    return {
        **design,
        "io_pins": {
            "number": io_pins.get("number", len(pin_list)),
            "sample": [
                name
                for pin in pin_list[:sample_size]
                if isinstance(pin, dict) and (name := pin.get("name"))
            ],
            "omitted": len(pin_list) - sample_size,
        },
    }


def compact_runtime(runtime: object) -> object:
    if not isinstance(runtime, dict) or not isinstance(mpcs := runtime.get("mpcs"), list):
        return runtime
    compact_mpcs = []
    for mpc in mpcs:
        if (
            isinstance(mpc, dict)
            and isinstance(spec := mpc.get("spec"), dict)
            and isinstance(designs := spec.get("designs"), list)
        ):
            mpc = {**mpc, "spec": {**spec, "designs": [_compact_design(d) for d in designs]}}
        compact_mpcs.append(mpc)
    return {**runtime, "mpcs": compact_mpcs}
