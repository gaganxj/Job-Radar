"""One place that talks to Claude. Every call returns a validated Pydantic object."""

from __future__ import annotations

import os
from typing import TypeVar

from pydantic import BaseModel

MODEL = os.environ.get("JOB_RADAR_MODEL", "claude-sonnet-5-5")

T = TypeVar("T", bound=BaseModel)
_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic  # imported lazily so --dry-run works without credentials
        _client = anthropic.Anthropic()
    return _client


def ask(schema: type[T], system: str, user: str, *, effort: str = "medium",
        max_tokens: int = 16000) -> T:
    """Structured-output call. Raises if the model refuses, runs out of tokens or returns nothing."""
    r = _get_client().beta.messages.parse(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": effort},
        # If a safety classifier declines, the API retries on a fallback model in the same call.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if r.stop_reason == "refusal":
        raise RuntimeError(f"model declined ({getattr(r.stop_details, 'category', None)})")
    if r.stop_reason == "max_tokens":
        raise RuntimeError("response cut off at max_tokens")
    if r.parsed_output is None:
        raise RuntimeError("no structured output returned")
    return r.parsed_output
