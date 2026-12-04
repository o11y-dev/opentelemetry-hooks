"""Antigravity hook parsing; independent of the telemetry runtime."""
from .events import _CANONICAL_EVENT, _ANTIGRAVITY_NATIVE_EVENTS
from .base import BaseParser


class AntigravityEventAdapter(BaseParser):
    provider = "antigravity"
    # Preserve the compatibility runner's historic model/agent lifecycle names.
    event_aliases = {
        key: value for key, value in _CANONICAL_EVENT.items() if key.startswith(("Before", "After"))
    }
    response_fields = ("response", "output", "last_assistant_message")

    event_text_fields = {**BaseParser.event_text_fields,
                         "PreInvocation": ("prompt", "user", ("lastUserInput",))}

    def normalize(self, original_event_name, event_name, data, session_ctx=None):
        event = super().normalize(original_event_name, event_name, data, session_ctx=session_ctx)
        event.lifecycle_data.pop("_hook_native_antigravity", None)
        event.lifecycle_data.pop("_hook_generation_pending", None)
        if original_event_name in _ANTIGRAVITY_NATIVE_EVENTS:
            # Determined from the observed callback name, not a provider private key.
            event.lifecycle_data["_hook_native_antigravity"] = True
            if original_event_name == "Stop" and data.get("fullyIdle") is False:
                event.lifecycle_data["_hook_generation_pending"] = True
        return event

    def _normalize_provider_fields(self, event_name: str, data: dict) -> None:
        call = data.pop("toolCall", None)
        if isinstance(call, dict):
            for source, target in (("id", "tool_use_id"), ("name", "tool_name"), ("args", "tool_input")):
                if source in call:
                    data.setdefault(target, call[source])
        if event_name == "PostToolUse" and "result" in data:
            data.setdefault("tool_response", data.pop("result"))
        for source, target in (("stepIdx", "step_idx"), ("invocationNum", "invocation_num"),
                               ("initialNumSteps", "initial_num_steps"), ("executionNum", "execution_num"),
                               ("terminationReason", "termination_reason"), ("fullyIdle", "fully_idle"),
                               ("continuationActive", "continuation_active")):
            if source in data:
                data.setdefault(target, data[source])
        if event_name in {"PostToolUse", "Stop"} and data.get("error"):
            data.setdefault("status", "error")
        if event_name == "Stop" and data.get("termination_reason") == "ERROR":
            data.setdefault("status", "error")
        super()._normalize_provider_fields(event_name, data)
