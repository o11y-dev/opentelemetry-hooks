"""Passive response contracts for native hook runners."""
from dataclasses import dataclass
from typing import Optional
from ..parsers.events import _CODEX_EVENTS

@dataclass(slots=True)
class GovernanceResponse:
    """Governance-oriented response fields that adapters can project to stdout later."""

    continue_: Optional[bool] = None
    stop_reason: Optional[str] = None
    system_message: Optional[str] = None
    suppress_output: Optional[bool] = None
    hook_specific_output: Optional[dict] = None


class HookResponseAdapter:
    """Runner-specific adapter for stdout response envelopes."""

    def __init__(self, local_spans=None):
        self._local_spans = local_spans or (lambda: None)

    def build_payload(
        self,
        event_name: str,
        data: dict,
        governance: Optional[GovernanceResponse] = None,
    ) -> Optional[dict]:
        payload = {"continue": True}
        local_spans = self._local_spans()
        if local_spans is not None:
            payload["local_spans"] = local_spans
        return self._merge_governance(payload, governance)

    @staticmethod
    def _merge_governance(payload: Optional[dict], governance: Optional[GovernanceResponse]) -> Optional[dict]:
        if governance is None:
            return payload
        merged = dict(payload or {})
        if governance.continue_ is not None:
            merged["continue"] = governance.continue_
        if governance.stop_reason is not None:
            merged["stopReason"] = governance.stop_reason
        if governance.system_message is not None:
            merged["systemMessage"] = governance.system_message
        if governance.suppress_output is not None:
            merged["suppressOutput"] = governance.suppress_output
        if governance.hook_specific_output is not None:
            merged["hookSpecificOutput"] = governance.hook_specific_output
        return merged


class CursorHookResponseAdapter(HookResponseAdapter):
    """Cursor permission hooks require a decision, not a continue envelope."""

    _PERMISSION_EVENTS = {"PreToolUse", "SubagentStart", "BeforeShellExecution", "BeforeMCPExecution", "BeforeReadFile"}

    def build_payload(self, event_name, data, governance=None):
        if event_name in self._PERMISSION_EVENTS:
            payload = {"permission": "deny" if governance and governance.continue_ is False else "allow"}
            if governance and governance.stop_reason:
                payload["user_message"] = governance.stop_reason
            return payload
        return super().build_payload(event_name, data, governance)


class CodexHookResponseAdapter(HookResponseAdapter):
    """Codex has event-specific stdout contracts that differ from the default envelope."""

    # Only Stop uses the default continuation envelope; other events are passive.
    _JSON_RESPONSE_EVENTS = frozenset({"Stop"})
    _SILENT_SUCCESS_EVENTS = frozenset(set(_CODEX_EVENTS).difference(_JSON_RESPONSE_EVENTS))

    def build_payload(
        self,
        event_name: str,
        data: dict,
        governance: Optional[GovernanceResponse] = None,
    ) -> Optional[dict]:
        if governance is None:
            if event_name in self._JSON_RESPONSE_EVENTS:
                return {"continue": True}
            if event_name in self._SILENT_SUCCESS_EVENTS:
                return None
            return super().build_payload(event_name, data, governance)

        base_payload = {"continue": True} if event_name in self._JSON_RESPONSE_EVENTS else {}
        return self._merge_governance(base_payload, governance)


class GeminiHookResponseAdapter(HookResponseAdapter):
    def build_payload(self, event_name, data, governance=None):
        if event_name == "BeforeToolSelection":
            return {}  # This event accepts only toolConfig, not continue/decision.
        return super().build_payload(event_name, data, governance)


class AntigravityHookResponseAdapter(HookResponseAdapter):
    """Native observer hooks acknowledge without requesting another turn."""

    def build_payload(self, event_name, data, governance=None):
        original = data.get('hookEventName') or data.get('_hook_original_event')
        if isinstance(original, str) and original in {
            'SessionStart', 'PreInvocation', 'PostInvocation', 'PreToolUse', 'PostToolUse', 'Stop',
        }:
            if original == 'PreToolUse' or event_name == 'PreToolUse':
                return {'decision': 'allow'}
            if original == 'Stop' or event_name == 'Stop':
                return {'decision': 'stop'}
            return {}
        return super().build_payload(event_name, data, governance)

