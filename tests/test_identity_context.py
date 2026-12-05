"""Client metadata is resolved from one application's explicit configuration."""
from types import SimpleNamespace

import pytest

from otel_hooks import identity
from otel_hooks.capture import CapturePolicy
from otel_hooks.enrichment import populate_span


class Span:
    def __init__(self):
        self.attributes = {}

    def set_attribute(self, name, value):
        self.attributes[name] = value


def test_resolvers_snapshot_versions_without_reading_later_process_changes(monkeypatch):
    settings = {'CLAUDE_CODE_VERSION': 'first', 'IDE_OTEL_CLIENT_VERSION': 'generic-first'}
    first = identity.ClientIdentityResolver(settings)
    settings['CLAUDE_CODE_VERSION'] = 'mutated-source'
    second = identity.ClientIdentityResolver({'CLAUDE_CODE_VERSION': 'second'})
    monkeypatch.setenv('CLAUDE_CODE_VERSION', 'ambient')
    assert first.detect_client_version({}, 'claude') == 'first'
    assert second.detect_client_version({}, 'claude') == 'second'
    assert first.detect_client_version({}, 'opencode') == 'generic-first'
    assert identity._detect_client_version({}, 'claude', identity_resolver=first) == 'first'
    assert first.detect_client_version({'client_version': 'observed'}, 'claude') == 'observed'
    assert first.detect_client_version({}, 'claude') == 'first'


def test_codex_probe_and_failed_probe_cache_belong_to_each_resolver(monkeypatch):
    calls = []
    first = identity.ClientIdentityResolver({'PATH': '/first'}, probe=lambda env: calls.append(env['PATH']) or 'one')
    second = identity.ClientIdentityResolver({'PATH': '/second'}, probe=lambda env: calls.append(env['PATH']) or None)
    monkeypatch.setattr(identity, '_CODEX_VERSION_CACHE', 'legacy-cache')
    monkeypatch.setattr(identity, '_CODEX_VERSION_DETECTED', True)
    assert first.detect_client_version({}, 'codex') == 'one'
    assert second.detect_client_version({}, 'codex') is None
    assert first.detect_client_version({}, 'codex') == 'one'
    assert second.detect_client_version({}, 'codex') is None
    assert calls == ['/first', '/second']


@pytest.mark.parametrize('source', ['payload', 'configured'])
def test_known_codex_version_avoids_optional_subprocess(source):
    def unexpected(_environment):
        raise AssertionError('version already known')
    resolver = identity.ClientIdentityResolver({'CODEX_VERSION': 'configured'}, probe=unexpected)
    payload = {'app_version': 'payload'} if source == 'payload' else {}
    assert resolver.detect_client_version(payload, 'codex') == source


def test_default_probe_receives_only_explicit_process_prerequisites(monkeypatch):
    observed = []
    def run(argv, **options):
        observed.append((argv, options))
        return SimpleNamespace(returncode=0, stdout='codex 1.2.3\n')
    monkeypatch.setattr(identity.subprocess, 'run', run)
    resolver = identity.ClientIdentityResolver({
        'PATH': '/isolated', 'LANG': 'C.UTF-8', 'HTTPS_PROXY': 'http://proxy.test',
        'NODE_EXTRA_CA_CERTS': '/trust/ca.pem', 'OPENAI_API_KEY': 'synthetic-marker',
        'CODEX_HOME': '/unrelated', 'CODEX_TOKEN': 'synthetic-marker', 'HOME': '/unrelated',
    })
    assert resolver.detect_client_version({}, 'codex') == 'codex 1.2.3'
    assert resolver.detect_client_version({}, 'codex') == 'codex 1.2.3'
    assert len(observed) == 1
    argv, options = observed[0]
    assert argv == ['codex', '--version']
    assert options['env'] == {'PATH': '/isolated', 'LANG': 'C.UTF-8', 'HTTPS_PROXY': 'http://proxy.test',
                              'NODE_EXTRA_CA_CERTS': '/trust/ca.pem'}
    assert options['timeout'] == 2


def test_claude_entrypoint_and_native_engine_evidence_are_instance_local(monkeypatch):
    first = identity.ClientIdentityResolver({'CLAUDE_CODE_ENTRYPOINT': 'cli'})
    second = identity.ClientIdentityResolver({})
    monkeypatch.setenv('CLAUDE_CODE_ENTRYPOINT', 'ambient')
    assert first.detect_agent_engine({}) == 'claude'
    assert second.detect_agent_engine({}) is None
    monkeypatch.delenv('CLAUDE_CODE_ENTRYPOINT')
    assert first.detect_agent_engine({}) == 'claude'
    assert second.detect_agent_engine({}) is None
    assert first.detect_agent_engine({'conversation_id': 'cursor-native'}) == 'cursor'
    assert second.resolved_agent_engine({'_hook_observed_agent_engine': 'gemini'}, ide='claude') == 'gemini'
    assert identity._resolved_agent_engine({}, identity_resolver=first) == 'claude'


def test_enrichment_uses_explicit_identity_resolver(monkeypatch):
    resolver = identity.ClientIdentityResolver({'CURSOR_VERSION': 'snapshot-version'})
    monkeypatch.setenv('CURSOR_VERSION', 'ambient-version')
    span = Span()
    populate_span(span, 'AfterAgentThought', {'_hook_observed_time_ns': 10, 'conversation_id': 'native'},
                  'cursor', capture_policy=CapturePolicy(), identity_resolver=resolver)
    assert span.attributes['o11y.client.version'] == 'snapshot-version'
    assert span.attributes['o11y.client.name'] == 'cursor'


def test_helper_and_resolver_preserve_confirmed_native_identity():
    resolver = identity.ClientIdentityResolver({'CLAUDE_CODE_ENTRYPOINT': 'cli'})
    span = Span()
    data = {'_hook_observed_agent_engine': 'cursor'}
    identity._set_client_identity_attributes(span, 'claude', data=data, identity_resolver=resolver)
    assert span.attributes == {'o11y.client.name': 'cursor', 'o11y.client.wrapper': 'claude',
                               'o11y.client.agent_engine': 'cursor'}
