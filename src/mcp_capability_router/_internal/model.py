"""The base class and field types of configuration and request models."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    InstanceOf,
    Strict,
    create_model,
)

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


def sequence_of(item: type) -> Any:
    """A non-string sequence of `item` instances, checked without being copied."""

    def check(value: Sequence[Any]) -> Sequence[Any]:
        if isinstance(value, str | bytes | bytearray):
            msg = "must be a sequence of items, not a string"
            raise ValueError(msg)
        if not all(isinstance(element, item) for element in value):
            msg = f"every item must be a {item.__name__}"
            raise ValueError(msg)
        return value

    return Annotated[InstanceOf[Sequence], AfterValidator(check)]


def mapping_of_text() -> Any:
    """A mapping of strings to strings, checked without being copied."""

    def check(value: Mapping[Any, Any]) -> Mapping[Any, Any]:
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            msg = "keys and values must be strings"
            raise ValueError(msg)
        return value

    return Annotated[InstanceOf[Mapping], AfterValidator(check)]


class FieldValidator:
    """Validates fields of a frozen dataclass request in its `__post_init__`.

    The fields are declared like those of a `FrozenModel`, by a function that
    returns their types, so that types defined by modules importing the request
    resolve on first use. Validated values replace the given ones, so `"tool"`
    becomes `CapabilityType.TOOL`; collections are checked, not copied.
    """

    def __init__(self, name: str, fields: Callable[[], Mapping[str, Any]]) -> None:
        """Validate the fields returned by `fields` for the request named `name`."""
        self._name = name
        self._fields = fields
        self._model: type[FrozenModel] | None = None

    def __call__(self, request: object) -> None:
        """Validate the fields of `request` and store the validated values.

        Raises:
            pydantic.ValidationError: If a value is invalid.
        """
        if self._model is None:
            definitions: dict[str, Any] = {
                name: (annotation, ...) for name, annotation in self._fields().items()
            }
            self._model = create_model(self._name, __base__=FrozenModel, **definitions)
        names = self._model.model_fields
        validated = self._model.model_validate({name: getattr(request, name) for name in names})
        for name in names:
            object.__setattr__(request, name, getattr(validated, name))
