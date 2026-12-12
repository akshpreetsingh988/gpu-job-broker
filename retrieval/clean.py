"""Cleaning text for search: secret redaction, noise-line removal, tokens.

Order matters: secrets are redacted first, so that lines which differ only in the
secret's value (a different token on each log) become the same line pattern.
"""

from __future__ import annotations

import re

# --- secrets (A35) ----------------------------------------------------------

_SECRET_PATTERNS = [
    # Authorization: Bearer abc.def  -> Authorization: Bearer [REDACTED]
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1[REDACTED]"),
    # SERVICE_PASSWORD=..., API_KEY: ..., my_token=...  -> NAME=[REDACTED]
    (re.compile(r"(?i)\b(\w*(?:password|passwd|secret|api[_-]?key|token|credential)\w*\s*[=:]\s*)\S+"),
     r"\1[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# --- line patterns ------------------------------------------------------------

def line_pattern(line: str) -> str:
    """The shape of a log line: numbers replaced, so 'epoch 3' and 'epoch 40' match."""
    return re.sub(r"\d+", "N", line.strip().lower())


# --- tokens -------------------------------------------------------------------

STOPWORDS = frozenset("""
a an the and or but if of to in on at by for from with without into onto over under after before
is are was were be been being am do does did done has have had having it its this that these those
i me my we our you your he she they them their his her what which who whom where when why how
can could should would will shall may might must not no yes so than then there here just only also
very too some any all each both few more most other such own same again once about up down off
one two three four five six seven eight nine ten get got keep keeps kept says said
""".split())


def _split_camel(text: str) -> str:
    # cublasLtMatmulAlgo -> cublas Lt Matmul Algo ; OutOfMemoryError -> Out Of Memory Error.
    # Short words are left alone, so "NaN" stays "nan" instead of becoming "Na N".
    def split(m: re.Match) -> str:
        word = m.group(0)
        if len(word) <= 4:
            return word
        word = re.sub(r"([a-z])([A-Z])", r"\1 \2", word)
        return re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", word)

    return re.sub(r"[A-Za-z]+", split, text)


def stem(token: str) -> str:
    """A light stemmer, enough to match expired/expire/expires and aborted/abort."""
    if token.isdigit() or len(token) <= 3:
        return token
    for suffix in ("ing", "ed", "es", "s", "e"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            if suffix == "s" and token.endswith("ss"):
                continue
            token = token[: -len(suffix)]
            break
    if len(token) > 3 and token[-1] == token[-2] and token[-1] not in "aeiouls":
        token = token[:-1]  # runn -> run, stopp -> stop
    return token


def tokenize(text: str) -> list[str]:
    """Words for matching: split camelCase and punctuation, lowercase, drop stopwords,
    keep short numbers (exit codes like 137, HTTP codes like 401), drop long ones (ids, steps)."""
    tokens = []
    for raw in re.findall(r"[A-Za-z][A-Za-z0-9]*|\d+", _split_camel(text)):
        word = raw.lower()
        if word.isdigit():
            if len(word) <= 3:
                tokens.append(word)
            continue
        word = re.sub(r"\d+$", "", word)  # cudnn8 -> cudnn
        if len(word) < 2 or word in STOPWORDS:
            continue
        tokens.append(stem(word))
    return tokens
