"""Traceback-safe construction for portable public dataclass values.

Dataclass-generated ``__init__`` functions retain their raw arguments when a
``__post_init__`` validator raises. That is normally harmless, but a rejected
scalar subclass can carry an arbitrary sidecar. A caller retaining the public
exception would then retain that object graph through the generated traceback.

The installer keeps the generated constructor (and therefore its static typing
and introspection signature), but places a small public boundary around it. On
a normal validation failure it copies only an exact built-in message, clears
every unwound implementation frame, scrubs the partially initialized instance
and raw call arguments, and raises a fresh built-in error after leaving the
original exception context.
"""

from __future__ import annotations

import traceback
from collections.abc import MutableMapping
from contextlib import suppress
from dataclasses import fields, is_dataclass
from functools import wraps
from typing import Any, TypeVar, cast

_T = TypeVar("_T", bound=type[Any])
_FALLBACK_MESSAGE = "portable value could not be validated safely"


def guard_value_constructor(value_type: _T, field_names: tuple[str, ...] = ()) -> _T:
    """Install a traceback-safe boundary on one public value constructor."""

    if getattr(value_type.__init__, "__fastsim_traceback_safe__", False):
        return value_type
    original = value_type.__init__

    @wraps(original)
    def guarded(self: object, *args: object, **kwargs: object) -> None:
        failure: tuple[type[TypeError] | type[ValueError], str] | None = None
        try:
            original(self, *args, **kwargs)
        except (TypeError, ValueError) as error:
            error_type: type[TypeError] | type[ValueError]
            error_type = ValueError if type(error) is ValueError else TypeError
            message = error.args[0] if len(error.args) == 1 and type(error.args[0]) is str else _FALLBACK_MESSAGE
            failure = error_type, message

            implementation_traceback = error.__traceback__
            error.__traceback__ = None
            error.__cause__ = None
            error.__context__ = None
            with suppress(BaseException):
                traceback.clear_frames(implementation_traceback)
            implementation_traceback = None

            # ``self`` is retained by this boundary frame. Remove every raw
            # field value before the replacement exception can escape.
            for field_name in field_names:
                with suppress(BaseException):
                    object.__setattr__(self, field_name, None)
            with suppress(BaseException):
                instance_dict = object.__getattribute__(self, "__dict__")
                if type(instance_dict) is dict:
                    dict.clear(instance_dict)
            if isinstance(self, BaseException):
                with suppress(BaseException):
                    BaseException.__setattr__(self, "args", ())
                    BaseException.__setattr__(self, "__traceback__", None)
                    BaseException.__setattr__(self, "__cause__", None)
                    BaseException.__setattr__(self, "__context__", None)
            error = None  # type: ignore[assignment]
        else:
            return

        # The boundary frame itself is part of the escaped traceback. Clear
        # its variadic argument containers before raising the detached error.
        args = ()
        kwargs = {}
        if failure is not None:
            error_type, message = failure
            failure = None
            raise error_type(message) from None

    guarded.__fastsim_traceback_safe__ = True  # type: ignore[attr-defined]
    value_type.__init__ = cast(Any, guarded)
    return value_type


def install_module_dataclass_guards(namespace: MutableMapping[str, object], module_name: str) -> None:
    """Guard dataclasses defined by one public value module exactly once."""

    for candidate in tuple(namespace.values()):
        if (
            type(candidate) is type
            and candidate.__module__ == module_name
            and is_dataclass(candidate)
            and not getattr(candidate.__init__, "__fastsim_traceback_safe__", False)
        ):
            guard_value_constructor(candidate, tuple(field.name for field in fields(candidate)))


__all__: tuple[str, ...] = ()
