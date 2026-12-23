"""Advisory-step completion rendering in TTY progress output."""

from types import SimpleNamespace

from chipcompiler.cli.rendering import progress
from chipcompiler.cli.rendering.pretty import RED, YELLOW
from chipcompiler.data import StateEnum


class _Buffer:
    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, text: str) -> int:
        self.written.append(text)
        return len(text)

    def flush(self) -> None:
        pass


def test_finish_step_advisory_is_distinct_from_failure_with_and_without_color():
    plain = _Buffer()
    renderer = progress.RunProgressRenderer(plain, width_fn=lambda: 80, color=False)
    renderer.finish_step(
        "emir",
        "iPDN",
        "incomplete",
        "0:00:05",
        "step/emir/emir.log",
        "ecc log emir",
        success=False,
        advisory=True,
    )
    out = "".join(plain.written)
    assert "! emir (iPDN) incomplete (advisory) 0:00:05\n" in out
    assert not any(line.startswith(("+ ", "x ")) for line in out.splitlines())

    colored = _Buffer()
    color_renderer = progress.RunProgressRenderer(colored, width_fn=lambda: 80, color=True)
    color_renderer.finish_step(
        "emir",
        "iPDN",
        "incomplete",
        "0:00:05",
        "step/emir/emir.log",
        "ecc log emir",
        success=False,
        advisory=True,
    )
    color_out = "".join(colored.written)
    assert YELLOW in color_out
    assert RED not in color_out


def test_render_step_completion_skips_failure_context_only_for_advisory_incomplete(
    tmp_path, monkeypatch
):
    failure_calls: list[str] = []
    monkeypatch.setattr(
        progress,
        "_maybe_render_failure_context",
        lambda _r, _lp, _rl, step_token, *_args: failure_calls.append(step_token),
    )
    workspace = SimpleNamespace(directory=str(tmp_path), flow=SimpleNamespace(data={"steps": []}))

    # Advisory step Incomplete -> advisory marker, no failure-context dump.
    buf = _Buffer()
    renderer = progress.RunProgressRenderer(buf, width_fn=lambda: 80, color=False)
    step = SimpleNamespace(name="emir", tool="iPDN", log=SimpleNamespace(file=""))
    finished = progress._render_step_completion(
        renderer,
        workspace,
        step,
        StateEnum.Imcomplete,
        None,
        None,
        color=False,
        verbose=True,
        runtime="0:00:02",
    )
    assert finished is False
    assert "! emir (iPDN) incomplete (advisory) 0:00:02\n" in "".join(buf.written)
    assert failure_calls == []

    # Advisory step Invalid -> real failure marker + failure-context dump.
    buf_fail = _Buffer()
    renderer_fail = progress.RunProgressRenderer(buf_fail, width_fn=lambda: 80, color=False)
    progress._render_step_completion(
        renderer_fail,
        workspace,
        step,
        StateEnum.Invalid,
        None,
        None,
        color=False,
        verbose=True,
        runtime="0:00:02",
    )
    assert "x emir (iPDN) invalid 0:00:02\n" in "".join(buf_fail.written)
    assert failure_calls == ["emir"]

    # Non-advisory step Incomplete -> real failure marker + failure-context dump.
    buf_non_adv = _Buffer()
    renderer_non_adv = progress.RunProgressRenderer(buf_non_adv, width_fn=lambda: 80, color=False)
    place = SimpleNamespace(name="placement", tool="dreamplace", log=SimpleNamespace(file=""))
    progress._render_step_completion(
        renderer_non_adv,
        workspace,
        place,
        StateEnum.Imcomplete,
        None,
        None,
        color=False,
        verbose=True,
        runtime="0:00:03",
    )
    assert "x placement (dreamplace) incomplete 0:00:03\n" in "".join(buf_non_adv.written)
    assert failure_calls == ["emir", "placement"]
