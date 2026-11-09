"""Detach bounded native failure text before releasing exception references."""

from __future__ import annotations

import re

from fastsim.runtime._validation import bounded_exception_text, bounded_type_name

# Leave room for the adapter prefix and the public RuntimeInvariantError label
# inside the runtime's 4096-character diagnostic text boundary.
_LIMIT = 3840
_MESSAGE_LIMIT = 2048
_CHAIN_LIMIT = 8
_SECRET = re.compile(
    r"(?i)(\b(?:authorization|password|passwd|token|api[_-]?key|secret)\b"
    r"[\"']?\s*[:=]\s*[\"']?)(?:Bearer\s+)?[^\s,;\"']+"
)
_URL_CREDENTIAL = re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)


def _message(error: BaseException) -> str:
    # Worker errors contain a remote traceback in their message. Retain its
    # final exception as well as the operation prefix when the payload is long.
    text = bounded_exception_text(error, limit=16 * _MESSAGE_LIMIT)
    text = _SECRET.sub(r"\1<redacted>", text)
    text = _URL_CREDENTIAL.sub(r"\1<redacted>@", text)
    if len(text) > _MESSAGE_LIMIT:
        marker = "\n...[omitted]...\n"
        half = (_MESSAGE_LIMIT - len(marker)) // 2
        text = text[:half] + marker + text[-half:]
    return text


def render_failure_detail(error: BaseException) -> str:
    """Return portable text only; never retain provider exceptions or frames.

    UniRoboSim stores the worker failure in ``cause`` as well as Python's
    exception chain. Follow both, with finite breadth/depth and cycle bounds.
    No traceback locals or arbitrary provider attributes are serialized.
    """

    pending: list[tuple[str, BaseException]] = [("error", error)]
    seen: set[int] = set()
    parts: list[str] = []
    while pending and len(seen) < _CHAIN_LIMIT:
        relation, current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        parts.append(f"{relation} {bounded_type_name(current)}: {_message(current)}")
        for attribute in ("__cause__", "cause", "__context__"):
            try:
                child = getattr(current, attribute, None)
            except BaseException:
                continue
            if isinstance(child, BaseException) and id(child) not in seen:
                pending.append((attribute, child))
    if pending:
        parts.append("[exception chain truncated]")
    text = "\n".join(parts)
    if len(text) > _LIMIT:
        # Keep the native error suffix, including the remote traceback ending.
        marker = "\n...[truncated]...\n"
        half = (_LIMIT - len(marker)) // 2
        text = text[:half] + marker + text[-half:]
    return text
