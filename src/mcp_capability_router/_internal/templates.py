"""Expansion of the URI templates of resource templates."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..errors import InvalidRequestError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..models import ResourceTemplate


def expand_template(
    template: ResourceTemplate, arguments: Mapping[str, str | tuple[str, ...]]
) -> str:
    """Return the URI that `template` names for `arguments`.

    Every variable outside a trailing query expression is required, and names
    that the template does not use are rejected, so a value is never dropped
    and a URI is never structurally incomplete.

    Raises:
        InvalidRequestError: If the template is malformed, or `arguments` lack
            a required variable or name an unknown one.
    """
    from mcp.shared.uri_template import InvalidUriTemplate, UriTemplate

    try:
        parsed = UriTemplate.parse(template.uri_template)
    except InvalidUriTemplate as error:
        msg = f"resource template {template.capability_id!r} has an invalid URI template: {error}"
        raise InvalidRequestError(msg) from error
    names = parsed.variable_names
    unknown = sorted(arguments.keys() - set(names))
    if unknown:
        msg = f"resource template {template.capability_id!r} has no variables {unknown}"
        raise InvalidRequestError(msg)
    optional = parsed.query_variable_names
    missing = [name for name in names if name not in arguments and name not in optional]
    if missing:
        msg = f"resource template {template.capability_id!r} needs the variables {missing}"
        raise InvalidRequestError(msg)
    return parsed.expand(arguments)
