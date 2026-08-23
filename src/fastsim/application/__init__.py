"""Private application composition implementation.

Public callers use :mod:`fastsim.api`; plugins use the contracts exported by
:mod:`fastsim.plugins` and :mod:`fastsim.api`.  Composition and service-broker
objects deliberately have no package-level export.
"""

__all__: tuple[str, ...] = ()
