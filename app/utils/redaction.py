"""Mask common credential forms in text destined for display or model prompts."""

import re


_BEARER = re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]+", re.I)
_SECRET = re.compile(
    r"""(?i)(?P<key>(?:password|passwd|secret|api[_-]?key|access[_-]?token|authorization|密码|令牌)
    ["']?\s*[:=]\s*)(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^\s"',;}&]+)""", re.X,
)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_PEM = re.compile(r"-----BEGIN [^-]+PRIVATE KEY-----.*?(?:-----END [^-]+PRIVATE KEY-----|\Z)", re.S)
_URI_CREDENTIALS = re.compile(r"(://)[^\s/@:]+:[^\s/@]+@")


def redact_text(text: str) -> str:
    text = _PEM.sub("[redacted]", text)
    text = _JWT.sub("[redacted]", text)
    text = _BEARER.sub("[redacted]", text)
    text = _URI_CREDENTIALS.sub(r"\1[redacted]@", text)
    return _SECRET.sub(r"\g<key>[redacted]", text)
