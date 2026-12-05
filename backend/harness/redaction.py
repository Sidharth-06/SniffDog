"""Secret redaction for anything that leaves the machine: fix reports, shares, exports.

Reports carry log lines, alert annotations and free-text notes, any of which can hold a
credential. Redaction runs before a report is hashed, so the shared artifact and the audit
record are the same (redacted) bytes. Patterns favour recall: a false positive costs a
"[REDACTED]" in a report, a false negative leaks a secret.
"""

from __future__ import annotations

import re

MARK = "[REDACTED]"

_PATTERNS: list[tuple[re.Pattern, str]] = [
    # PEM private keys (multi-line)
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S), MARK),
    # credentials embedded in URLs: scheme://user:pass@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s:/@]+:[^\s@/]+@"), r"\1" + MARK + "@"),
    # Authorization headers and bearer/basic tokens
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MARK),
    # JSON Web Tokens
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"), MARK),
    # well-known token formats
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MARK),  # AWS access key id
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), MARK),  # AWS temporary key id
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), MARK),  # GitHub
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"), MARK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), MARK),  # Slack
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), MARK),  # OpenAI / Anthropic style
    (re.compile(r"\bKGAT_[A-Za-z0-9]{16,}\b"), MARK),  # Kaggle
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), MARK),  # Hugging Face
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), MARK),  # Google API key
    # key=value / key: value pairs whose key names a secret
    (re.compile(r"(?i)\b([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key"
                r"|client[_-]?secret|credentials?|auth)[\w.-]*)(\"?\s*[:=]\s*\"?)[^\s\"',;&]+"),
     r"\1\2" + MARK),
]


def redact_text(text: str) -> tuple[str, int]:
    """(redacted text, number of redactions)."""
    total = 0
    for pattern, repl in _PATTERNS:
        text, n = pattern.subn(repl, text)
        total += n
    return text, total


def redact(value):
    """Deep-redact every string in a JSON-like structure. Returns (value, count)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out, total = {}, 0
        for k, v in value.items():
            out[k], n = redact(v)
            total += n
        return out, total
    if isinstance(value, (list, tuple)):
        items, total = [], 0
        for v in value:
            r, n = redact(v)
            items.append(r)
            total += n
        return items, total
    return value, 0
