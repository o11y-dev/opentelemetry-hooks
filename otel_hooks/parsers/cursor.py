"""Cursor hook parsing; independent of the telemetry runtime."""
import json
import math

from ..events import _CANONICAL_EVENT
from .base import BaseParser


class CursorEventAdapter(BaseParser):
    provider = "cursor"
    event_aliases = {
        key: value
        for key, value in _CANONICAL_EVENT.items()
        if key[:1].islower() and key not in {"userPromptSubmitted", "errorOccurred"}
    }

    def _normalize_provider_fields(self, event_name: str, data: dict) -> None:
        data.pop('_hook_cursor_child_result', None)
        if data.get("subagent_id") and not data.get("agent_id"):
            data["agent_id"] = data["subagent_id"]
        super()._normalize_provider_fields(event_name, data)
        # Selection labels do not identify the model that served a request.
        # Keep the original payload as hook attributes, but do not let these
        # labels replace an already observed model in canonical session state.
        for field in ("request_model", "model", "model_name"):
            value = data.get(field)
            if isinstance(value, str) and value.strip().lower() in {"auto", "default"}:
                data.pop(field)
        model_id = data.get("model_id")
        if isinstance(model_id, str) and model_id.strip() and model_id.strip().lower() not in {"auto", "default"}:
            # Cursor's resolved identity is stronger than the selection or
            # client-specific variant; the native fields remain available.
            data["request_model"] = model_id
        if (event_name == 'PostToolUse' and data.get('tool_name') in ('Subagent', 'Task')
                and isinstance(data.get('tool_output'), str)):
            try:
                result = json.loads(data['tool_output'])
            except (ValueError, TypeError, RecursionError):
                return
            if (not isinstance(result, dict) or not isinstance(result.get('agentId'), str)
                    or not result['agentId'] or type(result.get('isBackground')) is not bool
                    or not isinstance(result.get('status'), str)
                    or result['status'] not in {'success', 'error', 'cancelled'}):
                return
            child = self.capture_policy.redact({'agent_id': result['agentId']}).get('agent_id')
            if not child:
                return
            facts = {'session_id': child, 'background': result['isBackground'], 'status': result['status']}
            duration = result.get('durationMs')
            if (type(duration) is int and duration >= 0
                    or type(duration) is float and math.isfinite(duration) and duration >= 0):
                facts['duration_ms'] = duration
            data['_hook_cursor_child_result'] = facts
