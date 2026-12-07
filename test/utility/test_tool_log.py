import pytest

from chipcompiler.utility.tool_log import (
    LeveledLine,
    LineLevel,
    leveled_lines,
    line_level,
    message_id,
    progress_fields,
)


@pytest.mark.parametrize(
    ("line", "level"),
    [
        # The formats of the integrated tools, as they appear in step logs.
        ("ERROR: Module `gcd_wrong' not found!", LineLevel.ERROR),
        ("/w/origin/gcd.v:24: ERROR: syntax error, unexpected TOK_WIRE", LineLevel.ERROR),
        ("[ERROR DPL-0036] Detailed placement failed inside DPL.", LineLevel.ERROR),
        ("[ERROR   ] placement diverged", LineLevel.ERROR),
        (
            "[STA 20261130 10:20:59 sGw9E6Cz Sta.cc:12 \x1b[1;31mError\x1b[0m readSdc] bad",
            LineLevel.ERROR,
        ),
        ("Error: pin u1/A not found", LineLevel.ERROR),
        ("top.v:3:7: error: unknown module", LineLevel.ERROR),
        ("2026-11-30 16:28:29,290 - ws - ERROR - [STEP] synthesis failed", LineLevel.ERROR),
        ("Sizer failed for step preplace: signal=SIGSEGV(11)", LineLevel.CRASH),
        ("Segmentation fault (core dumped)", LineLevel.CRASH),
        ("[WARNING STA-0366] port 'clock_x' not found.", LineLevel.WARNING),
        (
            "[WARNING] target_density 0.4 is smaller than utilization 0.51, ignored",
            LineLevel.WARNING,
        ),
        (
            "[RCX 20261130 15:04:52 oexYE7sB RCX.cpp:72 \x1b[1;33mWarn\x1b[0m threads] using 8",
            LineLevel.WARNING,
        ),
        ("Warning: Replacing memory \\mem with list of registers.", LineLevel.WARNING),
        # Ordinary lines that merely contain the words.
        ('    "error": null,', None),
        ("Found 0 errors and 0 warnings.", None),
        ("[CTS 20261130 10:20:59 id Synthesis.cc:643 Info run] | Failed Clocks | 0 |", None),
        ("[ECC 20261130 10:20:59 id builder.h:124 Info logNumber] Nets segment : 0", None),
        ("[INFO   ] error budget 0.1", None),
    ],
)
def test_line_level(line, level):
    assert line_level(line) is level


def test_the_exception_that_ends_a_traceback_is_an_error():
    lines = [
        "start",
        "Traceback (most recent call last):",
        '  File "a.py", line 1, in run',
        "    raise ValueError('bad')",
        "ValueError: bad",
        "[WARNING] after",
    ]

    assert list(leveled_lines(lines)) == [
        LeveledLine(5, LineLevel.ERROR, "ValueError: bad"),
        LeveledLine(6, LineLevel.WARNING, "[WARNING] after"),
    ]


@pytest.mark.parametrize(
    ("line", "identifier"),
    [
        ("[WARNING STA-1140] lib a already exists.", "STA-1140"),
        ("[STA 20261130 10:20:59 id Sta.cc:12 Warn readLib] x", "Sta.cc:12"),
        ("Warning: plain", "Warning: plain"),
    ],
)
def test_message_id(line, identifier):
    assert message_id(line) == identifier


def test_progress_fields_of_a_dreamplace_iteration():
    line = (
        "[INFO   ] iteration  600, (  12,  3,  0), Obj 3.9E+02, DensityWeight 5.1E-08, "
        "HPWL 2.079357E+06, Overflow 1.2E-01, MaxDensity 3.0E+01"
    )

    assert progress_fields(line) == {"iteration": 600, "hpwl": 2079357.0, "overflow": 0.12}
    assert progress_fields("[INFO   ] Using Torch CPU device") is None
