"""Mask secret-shaped strings in text that is about to leave this machine (pure).

Every dashboard export -- clipboard copy, handoff, download -- passes its final text through
`mask` so a key an agent once printed or put on a command line is not handed on verbatim.
Native Agent handoffs also mask newly exposed tool results. Ordinary context and
explicit evidence reads still give local callers access to the underlying text.

This is a net for the common shapes, not a guarantee. It matches on shape (a known token
prefix, a private-key block, `KEY=value` where the key name says secret), so it can miss a
secret with no recognizable shape and can, rarely, mask an innocent string of the same shape.
Only the value is replaced; the label and a short prefix stay so a reader still knows what
was there.
"""
from __future__ import annotations

import re

MASK = "[REDACTED]"

# Tokens recognizable by a vendor prefix. Group 1 is kept as a hint.
_PREFIXED = re.compile(
    r"\b("
    r"sk-ant-[a-z0-9]{2,8}-"            # Anthropic
    r"|sk-(?:proj-|or-v1-|live-|test-)?"  # OpenAI / OpenRouter / Stripe-style
    r"|gh[pousr]_|github_pat_"          # GitHub
    r"|xox[abposr]-"                    # Slack
    r"|AKIA|ASIA"                        # AWS access key id
    r"|AIza"                             # Google API key
    r"|glpat-"                           # GitLab
    r"|hf_"                              # Hugging Face
    r"|npm_"                             # npm
    r")[A-Za-z0-9_\-]{16,}"
)

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)

# `Authorization: Bearer <token>` and bare `Bearer <token>`.
_BEARER = re.compile(r"(\bBearer\s+)[A-Za-z0-9._\-+/=]{20,}")

# KEY=value / "key": "value" / key: value, where the key name says it is secret.
_ASSIGNED = re.compile(
    r"""(?ix)
    (\b[A-Z0-9_\-]*(?:api[_-]?key|secret|token|passw(?:or)?d|credential|private[_-]?key)[A-Z0-9_\-]*
     ["']?\s*[:=]\s*["']?)
    ([^\s"'`,;]{12,})
    """)

# A value that is only a variable reference is not a secret: `$TOKEN`, `${API_KEY}`, `<token>`.
_REFERENCE = re.compile(r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^>]+>|\*+|x{6,}|\.\.\.)$", re.I)


def mask(text: str):
    """Return `(masked_text, count)`."""
    if not text:
        return text, 0
    count = 0

    def prefixed(match):
        nonlocal count
        count += 1
        return match.group(1) + MASK

    def bearer(match):
        nonlocal count
        count += 1
        return match.group(1) + MASK

    def assigned(match):
        nonlocal count
        value = match.group(2)
        if _REFERENCE.match(value) or MASK in value:
            return match.group(0)
        count += 1
        return match.group(1) + MASK

    def private_key(_match):
        nonlocal count
        count += 1
        return "-----BEGIN PRIVATE KEY-----" + MASK + "-----END PRIVATE KEY-----"

    text = _PRIVATE_KEY.sub(private_key, text)
    text = _PREFIXED.sub(prefixed, text)
    text = _BEARER.sub(bearer, text)
    text = _ASSIGNED.sub(assigned, text)
    return text, count
