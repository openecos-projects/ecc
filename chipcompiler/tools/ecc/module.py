import os

from .spef_io import find_spef_files, init_spef, spef_logical_stem, supports_gzip_spef

# ecc-tools loggers terminate the host process on error by default; embedded in
# Python they must raise instead so failures surface as Python exceptions.
os.environ.setdefault("ECC_LOGGER_THROW_ON_ERROR", "1")

STA_OUTPUT_MODES = frozenset(("report", "structured"))


def _normalize_sta_output_modes(output_modes) -> tuple[str, ...]:
    if isinstance(output_modes, str):
        output_modes = (output_modes,)
    try:
        modes = tuple(dict.fromkeys(output_modes))
    except TypeError as exc:
        raise ValueError("STA output_modes must be an iterable of mode names") from exc
    if not modes:
        raise ValueError("STA output_modes must request report, structured, or both")
    invalid_modes = set(modes) - STA_OUTPUT_MODES
    if invalid_modes:
        raise ValueError(f"Unsupported STA output modes: {sorted(invalid_modes)}")
    return modes
