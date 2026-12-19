"""Resolve the estimator's primary clock without running user Tcl in Python."""

import hashlib
import re
from dataclasses import dataclass, replace
from pathlib import Path

from chipcompiler.data.workspace.primary_clocks import parse_primary_clocks
from chipcompiler.data.workspace.sdc import NO_CLOCK_VIRTUAL_CLOCK, _tcl_word, no_clock_budget
from chipcompiler.data.workspace.sdc_inputs import SdcInputs


@dataclass(frozen=True)
class Constraints:
    source: str
    port: str | None
    frequency: float
    virtual: bool
    assumed: bool
    content: bytes = b""

    def resolve(self, clocks: dict) -> "Constraints":
        if self.content:
            return self
        inferred = clocks["inferredClocks"]
        port = self.port or (inferred[0] if inferred and not self.virtual else None)
        virtual = self.virtual or (not port and clocks["confirmedClockless"])
        period = 1000.0 / self.frequency
        if port:
            name = _tcl_word(port)
            lines = [
                f"create_clock -name {name} -period {period} [get_ports {name}]",
                f"set data_inputs [remove_from_collection [all_inputs] [get_ports {name}]]",
                "if {[llength $data_inputs]} {",
                f"    set_input_delay {period * 0.2} -clock {name} $data_inputs",
                "}",
                "if {[llength [all_outputs]]} {",
                f"    set_output_delay {period * 0.2} -clock {name} [all_outputs]",
                "}",
            ]
        elif virtual:
            name = NO_CLOCK_VIRTUAL_CLOCK
            lines = [
                f"create_clock -name {name} -period {period}",
                f"set_input_delay 0 -clock {name} [all_inputs]",
                f"set_output_delay 0 -clock {name} [all_outputs]",
                f"set_max_delay {period} -from [all_inputs] -to [all_outputs]",
            ]
        else:
            return self
        return replace(self, port=port, virtual=virtual, content=("\n".join(lines) + "\n").encode())

    def summary(self) -> dict:
        # An opaque user Tcl expression can still drive STA, but the nominal
        # synthesis budget cannot be used to derive Fmax from its slack.
        known = self.source != "user_sdc" or not self.assumed
        return {
            "clockPort": self.port,
            "clockPeriodNs": 1000.0 / self.frequency if known else 0.0,
            "targetFrequencyMhz": self.frequency if known else 0.0,
            "isVirtualClock": self.virtual,
            "sdcDigest": hashlib.sha256(self.content).hexdigest() if self.content else None,
        }


def _user_sdc(path: Path, content: bytes) -> Constraints:
    text = content.decode()
    if re.search(r"(?m)^\s*primary_clocks\s*=", text):
        inputs = SdcInputs.from_bytes(content, path)
        text = "\n".join(
            (
                inputs.primary_clocks,
                inputs.generated_clock_txt,
                inputs.clk_group_txt,
                inputs.io_constraint_txt,
                inputs.timing_exception_txt,
            )
        )
        content = text.encode()
    # Read the first primary declaration only. Preserve the full file for iSTA.
    commands = re.sub(r"\\\r?\n\s*", " ", text)
    declaration = re.search(r"(?m)^\s*create_clock\s+([^;\n]+)", commands)
    if declaration:
        args = declaration[1].strip()
        if "-name" not in args:
            args = "-name primary " + args
        virtual = "[" not in args and "$" not in args
        if virtual:
            args += " [get_ports virtual]"
        try:
            primary = parse_primary_clocks("create_clock " + args)[0]
        except ValueError:
            pass  # Tcl expressions are resolved by iSTA.
        else:
            port = primary.target if not virtual and primary.source_kind == "port" else None
            return Constraints(
                "user_sdc", port, primary.frequency_mhz, virtual, assumed=False, content=content
            )
    frequency, _ = no_clock_budget(None)
    return Constraints("user_sdc", None, frequency, virtual=False, assumed=True, content=content)


def constraints(
    path: Path | None, clock: str | None, frequency: float | None, *, no_clock: bool
) -> Constraints:
    if path and path.is_file() and (content := path.read_bytes()).strip():
        return _user_sdc(path, content)
    explicit = clock is not None or frequency is not None or no_clock
    target, source = no_clock_budget(frequency)
    return Constraints(
        "generated_from_args" if explicit else "auto_inferred",
        clock,
        target,
        no_clock,
        source == "default",
    )
