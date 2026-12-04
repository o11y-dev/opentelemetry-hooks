"""Best-effort credential redaction, shared by capture and text previews.

This is deliberately pattern based. Explicitly unmasked full capture remains an
opt-in way to retain original observability data.
"""
import re

REDACTION_REVISION = 2
REDACTED = '[REDACTED]'
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{24,}\b")
_HOME_RE = re.compile(r"/Users/[^/\s]+")
_WINDOWS_HOME_RE = re.compile(r"([A-Za-z]:[\\/]Users[\\/])[^\\/\r\n]+", re.IGNORECASE)
_QUOTED_OR_WORD = r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s'";,]+)'''
_CURL_USER_RE = re.compile(r'(?<![\w-])((?:--user)(?:\s*=\s*|\s+)|-u\s*)' + _QUOTED_OR_WORD)
_AUTH_HEADER_RE = re.compile(r'''(\b(?:proxy[-_])?authorization\s*:\s*)[^'"\r\n]+''', re.IGNORECASE)
_ASSIGNMENT_RE = re.compile(r'''(?<![\w])(["']?)([A-Za-z_][A-Za-z0-9_]*)(\1\s*[:=]\s*)(''' + _QUOTED_OR_WORD + ')')
_URI_USERINFO_RE = re.compile(r'(?<=://)[^/\s:@]+:[^/\s@]+@')
_CREDENTIAL_RE = re.compile(r'\b(?:(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,})\b')
_SENSITIVE_RE = re.compile(r'(?:^|_)(?:password|passwd|passphrase|token|api_key|apikey|access_token|auth_token|refresh_token|id_token|client_secret|private_key|secret|secret_key|secret_access_key|access_key_id|authorization|proxy_authorization|cookie|set_cookie|credentials?)$')


def sensitive_key(key):
    key = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', key)
    key = re.sub(r'[^a-z0-9]+', '_', key.lower()).strip('_')
    return bool(_SENSITIVE_RE.search(key))


def mask_text(text, *, generic_tokens=True):
    text = _CURL_USER_RE.sub(lambda m: m[1] + REDACTED, text)
    text = _AUTH_HEADER_RE.sub(lambda m: m[1] + REDACTED, text)
    def assignment(match):
        if not sensitive_key(match[2]):
            return match[0]
        quote = match[4][0] if match[4].startswith(('"', "'")) else ''
        value = match[4][1:-1] if quote else match[4]
        marker = '[REDACTED_TOKEN]' if generic_tokens and _TOKEN_RE.fullmatch(value) else REDACTED
        return match[1] + match[2] + match[3] + quote + marker + quote

    text = _ASSIGNMENT_RE.sub(assignment, text)
    text = _URI_USERINFO_RE.sub(REDACTED + '@', text)
    text = _CREDENTIAL_RE.sub('[REDACTED_TOKEN]', text)
    text = _EMAIL_RE.sub('[REDACTED_EMAIL]', text)
    if generic_tokens:
        text = _TOKEN_RE.sub('[REDACTED_TOKEN]', text)
    text = _HOME_RE.sub('/Users/[REDACTED]', text)
    return _WINDOWS_HOME_RE.sub(lambda m: m[1] + '[REDACTED]', text)
