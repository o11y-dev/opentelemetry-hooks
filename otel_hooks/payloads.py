"""Shared payload serialization and observation facts, without runtime setup."""
import hashlib
import json


def first_present(data: dict, keys: tuple):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def lower_or_none(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.strip().lower()
    return lowered or None


def stringify(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=True)
    return str(value)


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def payload_facts(data: dict) -> dict:
    """Measure original canonical payloads without retaining their content."""
    facts = {}
    for label in ('tool_input', 'tool_output', 'tool_response', 'mcp_input', 'mcp_output', 'result_json', 'output'):
        if data.get(label) is not None:
            text = stringify(data[label])
            facts[label] = {'length': len(text), 'bytes': len(text.encode('utf-8')),
                            'sha256': hash_text(text), 'hash_basis': 'legacy_stringify_utf8',
                            'serialization_version': '1'}
            canonical = (json.dumps(data[label], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                         if isinstance(data[label], (dict, list)) else text)
            facts[label]['bytes'] = len(canonical.encode('utf-8'))
            facts[label]['fingerprint.sha256'] = hash_text(canonical)
            facts[label]['fingerprint.basis'] = 'sorted_compact_json_utf8' if isinstance(data[label], (dict, list)) else 'utf8_text'
    return facts


def bound_tool_response_payload(data: dict, *, retain_content: bool = False, max_chars: int) -> None:
    """Bound a retained preview while preserving the original response facts."""
    value = data.get("tool_response")
    if value is None:
        return
    text = stringify(value)
    data["tool_response_length"] = len(text)
    data["tool_response_sha256"] = hash_text(text)
    # Normalization has already resolved this alias into the canonical field.
    data.pop("toolResponse", None)
    if len(text) <= max_chars:
        return
    data["tool_response_truncated"] = True
    if retain_content and max_chars > 0:
        data["tool_response"] = text[:max_chars]
    else:
        data.pop("tool_response", None)
