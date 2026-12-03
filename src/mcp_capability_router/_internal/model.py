"""The base class and field types of configuration and request models."""

from __future__ import annotations

import inspect
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, Strict

SERVER_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"

type ServerId = Annotated[str, Strict(), Field(pattern=SERVER_ID_PATTERN)]
"""1 to 64 letters, digits, hyphens, or underscores, starting with a letter or digit."""

type Text = Annotated[str, Strict()]
type NonEmptyText = Annotated[str, Strict(), Field(min_length=1)]
type Flag = Annotated[bool, Strict()]
type PositiveInt = Annotated[int, Strict(), Field(gt=0)]
type PositiveSeconds = Annotated[float, Strict(), Field(gt=0)]


class FrozenModel(BaseModel):
    """Immutable, closed, and finite: unknown fields and non-finite floats are rejected.

    Scalars are strict, so `True` is not a count and `"5"` is not a number.
    Collections accept any sequence and are stored as tuples. Objects of the
    libraries that the router builds on, such as a `tenacity.AsyncRetrying`, are
    checked with `isinstance`. Invalid values raise `pydantic.ValidationError`,
    whose messages name the invalid fields but never repeat their values, since
    targets, client options, and tool arguments may hold credentials.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        arbitrary_types_allowed=True,
        hide_input_in_errors=True,
    )


def instance_or_async_function(base: type, kind: str) -> AfterValidator:
    """Accept instances of `base` and async functions, as hooks of `kind`."""

    def check(value: Any) -> Any:
        if isinstance(value, base) or inspect.iscoroutinefunction(value):
            return value
        msg = f"{kind} {value!r} must subclass {base.__name__} or be an async function"
        raise ValueError(msg)

    return AfterValidator(check)
