"""Langfuse tracing. If LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY are set, every agent turn,
NLU call and approval decision is traced in Langfuse; otherwise `observe` is a no-op."""
from __future__ import annotations

import contextlib
import functools
import os
from typing import Any, Callable

from app.config import get_settings

_s = get_settings()
ENABLED = bool(_s.langfuse_public_key and _s.langfuse_secret_key)

if ENABLED:
    os.environ.setdefault("LANGFUSE_PUBLIC_KEY", _s.langfuse_public_key)
    os.environ.setdefault("LANGFUSE_SECRET_KEY", _s.langfuse_secret_key)
    os.environ.setdefault("LANGFUSE_HOST", _s.langfuse_host)
    from langfuse import get_client as _get_client
    from langfuse import observe as _lf_observe


def observe(name: str | None = None, **kwargs: Any) -> Callable:
    def deco(fn: Callable) -> Callable:
        if ENABLED:
            return _lf_observe(name=name or fn.__name__, **kwargs)(fn)

        @functools.wraps(fn)
        def wrapper(*a: Any, **kw: Any) -> Any:
            return fn(*a, **kw)

        return wrapper

    return deco


def trace_attributes(user_id: str, session_id: str, tags: list[str] | None = None):
    """Context manager that tags every span inside it with the customer and conversation."""
    if ENABLED:
        from langfuse import propagate_attributes

        return propagate_attributes(user_id=user_id, session_id=session_id, tags=tags)
    return contextlib.nullcontext()


def annotate(**metadata: Any) -> None:
    """Add metadata to the current span (no-op without Langfuse)."""
    if ENABLED:
        try:
            _get_client().update_current_span(metadata=metadata)
        except Exception:
            pass


def flush() -> None:
    if ENABLED:
        _get_client().flush()
