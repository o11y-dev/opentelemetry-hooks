"""Compatibility exports for shared hook event metadata."""
import re as re

from ..events import (
    _CANONICAL_EVENT as _CANONICAL_EVENT,
    _COPILOT_EVENTS as _COPILOT_EVENTS,
    _WINDSURF_EVENT_ALIASES as _WINDSURF_EVENT_ALIASES,
    _ANTIGRAVITY_NATIVE_EVENTS as _ANTIGRAVITY_NATIVE_EVENTS,
    _is_native_antigravity_payload as _is_native_antigravity_payload,
    _INPUT_ALIASES as _INPUT_ALIASES,
    _GENERATION_END_EVENTS as _GENERATION_END_EVENTS,
    _GENERATION_START_EVENTS as _GENERATION_START_EVENTS,
    _TRACE_ID_RE as _TRACE_ID_RE,
    _SPAN_ID_RE as _SPAN_ID_RE,
    _MCP_EVENTS as _MCP_EVENTS,
    _CODEX_EVENTS as _CODEX_EVENTS,
)
