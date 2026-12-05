"""Policy-local ownership learned from explicit native subagent relationships."""
import hashlib
import json
from pathlib import Path
import os
from .persistence import atomic_replace


class NativeSessionOwners:
    """Resolve transport session aliases without retaining callback content.

    The caller serializes updates with the policy's ownership lock. Aliases are
    provider scoped and conflicting ownership is never silently replaced.
    """

    def __init__(self, directory):
        self.directory = Path(directory)

    def _path(self, provider, identity):
        digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
        return self.directory / provider / (digest + '.json')

    def _read(self, provider, identity):
        if not isinstance(identity, str) or not identity:
            return None
        try:
            record = json.loads(self._path(provider, identity).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get('identity') != identity:
            return None
        owner = record.get('owner')
        return owner if isinstance(owner, str) and owner else None

    def resolve(self, provider, event, data):
        if provider != 'copilot':
            return data
        session = data.get('session_id')
        if not isinstance(session, str) or not session:
            return data
        agent, parent = data.get('agent_id'), data.get('parent_agent_id')
        evidence = (session, agent, parent) if event == 'SubagentStart' else (session, agent)
        identities = [value for value in evidence if isinstance(value, str) and value]
        owners = {owner for value in identities if (owner := self._read(provider, value))}
        if len(owners) > 1:
            return {**data, '_hook_unresolved_session_owner': True}
        owner = next(iter(owners), None)
        if owner is None:
            if not agent and not parent or event == 'SubagentStart' and parent == session:
                owner = session
            else:
                return {**data, '_hook_unresolved_session_owner': True}
        aliases = [owner]
        if event == 'SubagentStart':
            aliases.extend(value for value in (session, agent) if isinstance(value, str) and value)
        elif not agent and not parent:
            aliases.append(session)
        if any(self._read(provider, value) not in (None, owner) for value in aliases):
            return {**data, '_hook_unresolved_session_owner': True}
        for value in aliases:
            if self._read(provider, value) == owner:
                continue
            path = self._path(provider, value)
            temporary = path.with_suffix(f'.{os.getpid()}.tmp')
            encoded = json.dumps({'identity': value, 'owner': owner})
            atomic_replace(path, lambda stream: stream.write(encoded), temporary=temporary, cleanup=False)
        if owner == session:
            return data
        return {**data, 'session_id': owner, '_hook_native_session_id': session}
