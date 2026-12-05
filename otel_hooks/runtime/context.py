"""Explicit settings and invocation ownership, independent of the telemetry SDK."""
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
import os
import time
import uuid

from .. import bootstrap
from ..capture import CapturePolicy


@dataclass(frozen=True, slots=True)
class HookInvocation:
    source: str | None = None
    event: str | None = None
    registration_scope: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    hook_dir: str
    state_dir: str
    session_dir: str
    batch_dir: str
    lock_dir: str
    local_spans_dir: str
    cleanup_marker: str
    delivery_health_path: str

    @classmethod
    def resolve(cls, source_file: str, environment: Mapping[str, str]):
        home = environment.get('IDE_OTEL_HOOK_HOME') or bootstrap.resolve_hook_home(source_file)
        state = os.path.join(home, '.state')
        return cls(home, state, os.path.join(state, 'sessions'), os.path.join(state, 'batches'),
                   os.path.join(state, 'locks'), os.path.join(state, 'local_spans'),
                   os.path.join(state, 'last_cleanup'), os.path.join(state, 'delivery_health.json'))

    def for_policy(self, policy: CapturePolicy):
        root = os.path.join(self.state_dir, 'capture', policy.fingerprint)
        return replace(self, session_dir=os.path.join(root, 'sessions'),
                       batch_dir=os.path.join(root, 'batches'), lock_dir=os.path.join(root, 'locks'))


def preview_limit(environment: Mapping[str, str]) -> int:
    """Preserve legacy preview semantics separately from span attribute budgets."""
    try:
        return max(0, int(environment.get('IDE_OTEL_TEXT_MAX_CHARS', '4000')))
    except (ValueError, TypeError):
        return 4000


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    environment: Mapping[str, str] = field(repr=False)
    capture_policy: CapturePolicy = field(default_factory=CapturePolicy)
    text_preview_max_chars: int = 4000
    policy_sources: Mapping = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, 'environment', MappingProxyType(dict(self.environment)))
        object.__setattr__(self, 'policy_sources', MappingProxyType(dict(self.policy_sources)))

    def getenv(self, key: str, default=None):
        return self.environment.get(key, default)


@dataclass(slots=True)
class ExecutionBudget:
    deadline: float | None = None


@dataclass(frozen=True, slots=True)
class RuntimeContext:
    settings: RuntimeSettings
    paths: RuntimePaths
    invocation: HookInvocation = field(default_factory=HookInvocation)
    budget: ExecutionBudget = field(default_factory=ExecutionBudget, compare=False)
    clock: object = field(default=time, compare=False, repr=False)
    id_source: object = field(default=uuid.uuid4, compare=False, repr=False)

    @classmethod
    def create(cls, source_file: str, environment=None, *, clock=time, id_source=uuid.uuid4):
        environment = dict(os.environ if environment is None else environment)
        paths = RuntimePaths.resolve(source_file, environment)
        return cls(RuntimeSettings(environment, text_preview_max_chars=preview_limit(environment)),
                   paths, clock=clock, id_source=id_source)


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """Sanitized facts consumed by diagnostics without exposing configuration values."""
    package: Mapping
    privacy: Mapping
    exporter: Mapping
    state: Mapping
    policy_sources: Mapping
    detected_agent: str | None = None
    hook_schema_version: int = 3
    recent_delivery_failures: tuple[Mapping, ...] = ()

    def to_dict(self):
        return {'package': dict(self.package), 'privacy': dict(self.privacy),
                'exporter': dict(self.exporter), 'state': dict(self.state),
                'policy_sources': dict(self.policy_sources), 'detected_agent': self.detected_agent,
                'hook_schema_version': self.hook_schema_version,
                'recent_delivery_failures': [dict(record) for record in self.recent_delivery_failures]}


def default_source_file() -> str:
    return str(Path(__file__).resolve().parents[2] / 'otel_hook.py')
