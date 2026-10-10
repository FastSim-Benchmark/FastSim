"""Pinned release contracts shared by compilation and runtime discovery.

These declarations are requirements on the selected adapter release. They do
not probe an engine or substitute for runtime descriptor validation/negotiation.
"""

from types import MappingProxyType

GENESIS_PROVIDER_VERSION = "0.1.1"
GENESIS_COMPILER_CAPABILITIES = ("scene.command.attachment@1",)

BACKEND_COMPILER_CAPABILITIES = MappingProxyType({"genesis": frozenset(GENESIS_COMPILER_CAPABILITIES)})
