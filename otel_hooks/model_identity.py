"""Branch-local model identity and retry snapshots with explicit configuration."""
from dataclasses import dataclass, field
import json
import time
from typing import Optional
from .capture import CapturePolicy
from .payloads import first_present as _first_present, lower_or_none as _lower_or_none
from .semconv import text


def _infer_genai_provider(data: dict) -> Optional[str]:
    explicit = _lower_or_none(_first_present(data, ("provider_name", "provider", "model_provider", "vendor")))
    if explicit is not None:
        if explicit == "xai":
            return "x_ai"
        return explicit

    model = _lower_or_none(_first_present(data, ("response_model", "request_model", "model", "model_name")))
    if not model:
        return None
    if model.startswith("claude"):
        return "anthropic"
    if model.startswith(("gpt", "o1", "o3", "o4", "chatgpt", "text-embedding", "dall-e", "whisper")):
        return "openai"
    if model.startswith("gemini"):
        return "gcp.gemini"
    if model.startswith("mistral"):
        return "mistral_ai"
    if model.startswith("deepseek"):
        return "deepseek"
    if model.startswith("command") or model.startswith(("embed-", "rerank-")):
        return "cohere"
    if model.startswith("grok"):
        return "x_ai"
    if model.startswith("groq"):
        return "groq"
    return None


_MODEL_IDENTITY = '_hook_model_identity'


def _model_branch(data, session_ctx):
    agent = data.get('agent_id') or data.get('subagent_id') or ''
    return '' if agent == (session_ctx or {}).get('root_agent_id') else agent


def _model_observation_key(data, session_ctx):
    return json.dumps([data.get('session_id') or session_ctx.get('session_id'),
                       data.get('conversation_id') or session_ctx.get('conversation_id'),
                       data.get('_hook_provider_adapter') or session_ctx.get('ide'), _model_branch(data, session_ctx)],
                      sort_keys=True, separators=(',', ':'))


def prune_model_observations(session_ctx, now_ns, ttl_seconds):
    cutoff = now_ns - max(1, ttl_seconds) * 1_000_000_000
    observations = session_ctx.get('model_observations')
    if isinstance(observations, dict):
        session_ctx['model_observations'] = {key: value for key, value in observations.items()
                                           if value.get('observed_at_ns', now_ns) >= cutoff}


def remember_model_observation(session_ctx, data, *, capture_policy=None, configured_model=None, now_ns=None):
    """Remember redacted native identity only within the observed agent branch."""
    if not text(_first_present(data, ('request_model', 'model', 'model_name'))):
        return
    model, provider, _ = effective_model_provider(data, capture_policy=capture_policy, configured_model=configured_model)
    session_ctx['last_known_model'] = model
    observations = session_ctx.setdefault('model_observations', {})
    key = _model_observation_key(data, session_ctx)
    observations.pop(key, None)
    observations[key] = {'model': model, 'provider': provider,
                         'observed_at_ns': data.get('_hook_observed_time_ns') or now_ns or time.time_ns()}
    while len(observations) > 128:
        del observations[next(iter(observations))]


def freeze_model_identity(data, session_ctx=None, batch_model=None, *, capture_policy=None, configured_model=None):
    """Snapshot scalar identity, including unknown, before retryable persistence."""
    model, provider, basis = effective_model_provider(data, session_ctx, batch_model, capture_policy=capture_policy, configured_model=configured_model)
    return {**data, _MODEL_IDENTITY: {'model': model, 'provider': provider, 'basis': basis}}


def effective_model_provider(data: dict, session_ctx: Optional[dict] = None, batch_model: Optional[str] = None, *, capture_policy=None, configured_model=None):
    """Resolve one model/provider pair for sampling, enrichment and accounting."""
    frozen = data.get(_MODEL_IDENTITY)
    if data.get('_hook_model_exported') and isinstance(frozen, dict):
        return frozen.get('model'), frozen.get('provider'), frozen.get('basis')
    session_ctx = session_ctx or {}
    observations = session_ctx.get('model_observations')
    same_provider = data.get('_hook_provider_adapter', session_ctx.get('ide')) == session_ctx.get('ide')
    remembered = (observations.get(_model_observation_key(data, session_ctx), {})
                  if isinstance(observations, dict) else
                  {'model': session_ctx.get('last_known_model')} if not _model_branch(data, session_ctx) and same_provider else {})
    candidates = (
        ('provider', _first_present(data, ('request_model', 'model', 'model_name'))),
        (frozen.get('basis'), frozen.get('model')) if isinstance(frozen, dict) else ('session', remembered.get('model')),
    ) + (() if isinstance(frozen, dict) else (
        ('generation', batch_model),
        ('configuration', configured_model),
    ))
    basis, model = next(((basis, model) for basis, model in candidates if text(model)), (None, None))
    explicit = _first_present(data, ('provider_name', 'provider', 'model_provider', 'vendor'))
    if explicit is None and not text(data.get('response_model')) and basis != 'provider':
        explicit = frozen.get('provider') if isinstance(frozen, dict) else remembered.get('provider') if basis == 'session' else None
    policy = capture_policy or CapturePolicy()
    identities = policy.redact({'request_model': model, 'response_model': data.get('response_model'), 'provider': explicit})
    model = identities.get('request_model')
    # An observed response is stronger provider evidence than a remembered or
    # configured request model; an explicit provider remains authoritative.
    provider = _infer_genai_provider({'provider': identities.get('provider'),
                                      'model': identities.get('response_model') or model})
    return model, provider, basis


@dataclass(frozen=True, slots=True)
class ModelIdentityResolver:
    """Own model-resolution configuration without changing attribute enrichment."""
    capture_policy: CapturePolicy
    configured_model: str | None = None
    clock: object = field(default=time, repr=False, compare=False)

    def resolve(self, data, session_ctx=None, batch_model=None):
        return effective_model_provider(data, session_ctx, batch_model,
            capture_policy=self.capture_policy, configured_model=self.configured_model)

    def freeze(self, data, session_ctx=None, batch_model=None):
        return freeze_model_identity(data, session_ctx, batch_model,
            capture_policy=self.capture_policy, configured_model=self.configured_model)

    def remember(self, session_ctx, data):
        return remember_model_observation(session_ctx, data, capture_policy=self.capture_policy,
            configured_model=self.configured_model, now_ns=self.clock.time_ns())

    def prune(self, session_ctx, now_ns, ttl_seconds):
        return prune_model_observations(session_ctx, now_ns, ttl_seconds)
