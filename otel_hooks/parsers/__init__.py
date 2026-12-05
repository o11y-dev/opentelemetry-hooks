"""Provider parser registry; imports no SDK and performs no runtime setup."""
from collections.abc import Mapping

from ..capture import CapturePolicy
from .models import (
    ConversationRecord as ConversationRecord,
    AgentRelationship as AgentRelationship,
    WorkspaceIdentity as WorkspaceIdentity,
    NativeTelemetryContext as NativeTelemetryContext,
    CanonicalHookEvent as CanonicalHookEvent,
)
from .base import ProviderEventAdapter as ProviderEventAdapter
from .cursor import CursorEventAdapter as CursorEventAdapter
from .windsurf import WindsurfEventAdapter as WindsurfEventAdapter
from .claude import ClaudeEventAdapter as ClaudeEventAdapter
from .codex import CodexEventAdapter as CodexEventAdapter
from .gemini import GeminiEventAdapter as GeminiEventAdapter
from .antigravity import AntigravityEventAdapter as AntigravityEventAdapter
from .copilot import CopilotEventAdapter as CopilotEventAdapter
from .opencode import OpenCodeEventAdapter as OpenCodeEventAdapter
from .base import BaseParser as BaseParser


_PARSER_TYPES = {
    "cursor": CursorEventAdapter,
    "windsurf": WindsurfEventAdapter,
    "claude": ClaudeEventAdapter,
    "codex": CodexEventAdapter,
    "gemini": GeminiEventAdapter,
    "antigravity": AntigravityEventAdapter,
    "copilot": CopilotEventAdapter,
    "opencode": OpenCodeEventAdapter,
}


class _AdapterView(Mapping):
    """Compatibility instance lookup without retaining shared parser state."""

    def __getitem__(self, ide):
        return _PARSER_TYPES[ide]()

    def __iter__(self):
        return iter(_PARSER_TYPES)

    def __len__(self):
        return len(_PARSER_TYPES)


# These historical exports do not supply the authoritative parser factory.
_DEFAULT_EVENT_ADAPTER = ProviderEventAdapter()
_PROVIDER_EVENT_ADAPTERS = _AdapterView()


def get_parser(ide: str, *, capture_policy: CapturePolicy | None = None) -> BaseParser:
    return _PARSER_TYPES.get(ide, BaseParser)(capture_policy=capture_policy)


def _get_parser(ide: str, *, capture_policy: CapturePolicy, preview_limit: int) -> BaseParser:
    """Bind already-resolved runtime preview settings to a fresh parser."""
    parser = get_parser(ide, capture_policy=capture_policy)
    parser._preview_limit = max(0, preview_limit)
    return parser
