"""Persisted step notices and grouped run notices."""

from typing import NamedTuple, NotRequired, TypedDict

WARNING = "warning"
INFO = "info"

TARGET_DENSITY_IGNORED = "place.target_density_ignored"


class Notice(NamedTuple):
    code: str
    #: The parameter the tool decided about, and the value it had.
    param: str
    value: float
    #: The numbers of the decision, by name.
    values: dict[str, float]


class StepNotice(TypedDict):
    """A notice as the ledger keeps it."""

    code: str
    message: str
    #: ``warning`` or ``info``; a record without it is a warning.
    level: NotRequired[str]
    param: NotRequired[str]
    values: NotRequired[dict[str, float]]


class RunNotice(TypedDict):
    """The notices of one code that the steps of a run share."""

    code: str
    steps: list[str]
    message: str
