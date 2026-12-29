"""Step-scoped parameter keys and applicability."""

from typing import Final

from .common import ParamSchema

STEP_PARAMS_KEY: Final = "step_params"
#: The config whose parameters are step-scoped.
STEP_SCOPED_CONFIG: Final = "dreamplace"
#: Separator between the step and the parameter in a project override key.
STEP_KEY_SEPARATOR: Final = ":"
#: ``ecc.toml`` table holding step values: ``[params.step.<step>.<group>]``.
STEP_TABLE: Final = "step"


class ParameterStepError(ValueError):
    """A step-scoped parameter set without a step, or on a step it does not apply to."""

    def __init__(self, code: str, param: str, step: str | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.param = param
        self.step = step


def is_step_scoped(schema: ParamSchema) -> bool:
    """Whether *schema* holds one value per step: its primary target is the DreamPlace config."""
    target = schema.config_target
    return target is not None and target.config_key == STEP_SCOPED_CONFIG


def check_parameter_step(schema: ParamSchema, step: str | None) -> str | None:
    """*step* if it is a valid scope for *schema*; raises :class:`ParameterStepError` otherwise.

    A step-scoped parameter needs one of its declared steps; any other
    parameter is workspace-wide and takes ``None`` (a step there only names
    the step view it was edited from, which must still be declared).
    """
    if step is None:
        if is_step_scoped(schema):
            raise ParameterStepError(
                "parameter_step_required",
                schema.param,
                None,
                f"{schema.param} is set per step; name one of: {', '.join(schema.steps)}",
            )
        return None
    if not schema.applies_to(step) and not schema.workspace_wide:
        raise ParameterStepError(
            "parameter_not_applicable",
            schema.param,
            step,
            f"{schema.param} does not apply to step {step}",
        )
    return step


def step_key(step: str, param: str) -> str:
    return f"{step}{STEP_KEY_SEPARATOR}{param}"


def split_step_key(key: str) -> tuple[str | None, str]:
    """``("placement", "place.x")`` for ``"placement:place.x"``; ``(None, key)`` otherwise."""
    step, separator, param = key.partition(STEP_KEY_SEPARATOR)
    return (step.strip(), param.strip()) if separator else (None, key)
