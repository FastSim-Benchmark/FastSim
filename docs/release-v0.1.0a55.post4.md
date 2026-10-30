# FastSim 0.1.0a55.post4

Preserve the original Native worker exception when recorded render-state
application fails. The previous wrapper reported only the outer provider error,
then erased its Python cause/context while cleaning up references.

The adapter now captures bounded plain-text diagnostics before that cleanup:
Python cause/context and UniRoboSim's custom cause, up to eight unique exceptions
and 4096 characters total. Long worker tracebacks retain their ending. Common
credential fields and HTTP URL credentials are redacted. This does not retain
traceback objects or change state validation, rendering quality, retries, tick
advancement, settlement checks, or failure semantics.

The release is based on v0.1.0a55.post3 and preserves its strict visibility
contracts. Only the FastSim Core wheel changes; SDK, provider, Mission, cuRobo,
Genesis, Record, Replay, source assets and production configurations do not.

Validation: 33 focused tests pass on Python 3.12 both from clean source and from
the built wheel with official UniRoboSim 0.10.12. Tests include remote traceback,
disconnect, timeout, cycles, size limits, hostile exceptions, object release,
credential redaction, and the adapter's actual failed render-state path without
retry or tick/revision advancement. Architecture and packaging gates: 44 tests pass. Native GPU reproduction remains unverified
and must follow original Run cleanup and isolated single-owner admission.
