#!/usr/bin/env python3
"""Compatibility entry point for the hook application."""
from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.context import HookInvocation
from otel_hooks.runtime.responses import (
    GovernanceResponse, HookResponseAdapter, CursorHookResponseAdapter,
    CodexHookResponseAdapter, GeminiHookResponseAdapter, AntigravityHookResponseAdapter,
)
from otel_hooks.parsers import (
    BaseParser, get_parser, ProviderEventAdapter, CursorEventAdapter, WindsurfEventAdapter,
    ClaudeEventAdapter, CodexEventAdapter, GeminiEventAdapter, AntigravityEventAdapter,
    CopilotEventAdapter, OpenCodeEventAdapter, CanonicalHookEvent, ConversationRecord,
    AgentRelationship, WorkspaceIdentity, NativeTelemetryContext,
)
from otel_hooks.capture import CapturePolicy

__all__ = [
    'RuntimeApplication', 'HookInvocation', 'GovernanceResponse', 'HookResponseAdapter',
    'CursorHookResponseAdapter', 'CodexHookResponseAdapter', 'GeminiHookResponseAdapter',
    'AntigravityHookResponseAdapter', 'BaseParser', 'get_parser', 'ProviderEventAdapter',
    'CursorEventAdapter', 'WindsurfEventAdapter', 'ClaudeEventAdapter', 'CodexEventAdapter',
    'GeminiEventAdapter', 'AntigravityEventAdapter', 'CopilotEventAdapter', 'OpenCodeEventAdapter',
    'CanonicalHookEvent', 'ConversationRecord', 'AgentRelationship', 'WorkspaceIdentity',
    'NativeTelemetryContext', 'CapturePolicy', 'create_application', 'main',
]


def create_application(**kwargs):
    return RuntimeApplication(source_file=__file__, **kwargs)


def main() -> int:
    return create_application().run()


def __getattr__(name):
    # Legacy helper reads remain available; runtime state belongs to applications.
    from otel_hooks.runtime import application
    if name in application.__dict__:
        return application.__dict__[name]
    current = create_application()
    if hasattr(current, name):
        return getattr(current, name)
    raise AttributeError(name)


if __name__ == '__main__':
    from otel_hooks.cli import run_cli
    run_cli(runtime=create_application())
