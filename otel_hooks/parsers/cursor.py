"""Cursor hook parsing; independent of the telemetry runtime."""
from .events import _CANONICAL_EVENT
from .base import BaseParser


class CursorEventAdapter(BaseParser):
    provider = "cursor"
    event_aliases = {
        key: value
        for key, value in _CANONICAL_EVENT.items()
        if key[:1].islower() and key not in {"userPromptSubmitted", "errorOccurred"}
    }

    def _normalize_provider_fields(self, event_name: str, data: dict) -> None:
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
