"""Model identity and enrichment depend on supplied configuration only."""
from otel_hooks.capture import CapturePolicy
from otel_hooks.model_identity import ModelIdentityResolver
from otel_hooks import enrichment


class Span:
    def __init__(self):
        self.attributes = {}

    def set_attribute(self, name, value):
        self.attributes[name] = value


def test_resolvers_keep_configured_fallbacks_separate(monkeypatch):
    monkeypatch.setenv('CLAUDE_MODEL', 'ambient-model')
    first = ModelIdentityResolver(CapturePolicy(), configured_model='first-model')
    second = ModelIdentityResolver(CapturePolicy(), configured_model='second-model')
    assert first.resolve({}) == ('first-model', None, 'configuration')
    assert second.resolve({}) == ('second-model', None, 'configuration')
    assert first.resolve({'request_model': 'gpt-synthetic'}) == ('gpt-synthetic', 'openai', 'provider')


def test_exported_model_snapshot_survives_changed_fallback():
    original = ModelIdentityResolver(CapturePolicy(), configured_model='gpt-synthetic')
    data = original.freeze({})
    data['_hook_model_exported'] = True
    later = ModelIdentityResolver(CapturePolicy(), configured_model='claude-synthetic')
    assert later.resolve(data) == ('gpt-synthetic', 'openai', 'configuration')


def test_enrichment_uses_explicit_policy_and_preview_limit(monkeypatch):
    monkeypatch.setenv('IDE_OTEL_MASK_PROMPTS', 'true')
    monkeypatch.setenv('IDE_OTEL_TEXT_MAX_CHARS', '1')
    span = Span()
    enrichment._attach_text(span, 'response', 'abcdefghi',
                            capture_policy=CapturePolicy(mode='full', max_string_length=8), preview_limit=5)
    assert span.attributes['o11y.client.response.text'] == 'abcde'


def test_identity_capture_respects_supplied_policy(monkeypatch):
    monkeypatch.setenv('IDE_OTEL_CAPTURE_USER_IDENTITY', 'true')
    data = {'user': {'id': 'user', 'email': 'person@example.test'}}
    assert enrichment._collect_user_identity_attributes(data, capture_policy=CapturePolicy()) == {}
    assert enrichment._collect_user_identity_attributes(
        data, capture_policy=CapturePolicy(user_identity=True))['user.email'] == 'person@example.test'
