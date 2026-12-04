"""Codex hook parsing; independent of the telemetry runtime."""
import json
import re

from .base import BaseParser


class CodexEventAdapter(BaseParser):
    provider = "codex"

    def _normalize_provider_fields(self, event_name: str, data: dict) -> None:
        data.pop('_hook_spawned_agent_id', None)
        if event_name == 'PostToolUse' and data.get('tool_name') == 'spawn_agent':
            result = data.get('tool_response')
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except (ValueError, RecursionError):
                    result = None
            child = result.get('agent_id') if isinstance(result, dict) else None
            if isinstance(child, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}', child):
                # A native result supplies identity even when its content is
                # excluded. Retain only the safe policy-permitted identifier.
                permitted = self.capture_policy.redact({'agent_id': child}).get('agent_id')
                if permitted == child:
                    data['_hook_spawned_agent_id'] = child
        if event_name == "Interrupt":
            data["is_interrupt"] = True
            data.setdefault("status", "interrupted")
        super()._normalize_provider_fields(event_name, data)
