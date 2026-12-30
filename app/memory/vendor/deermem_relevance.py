"""DeerMem lexical relevance helpers adapted from DeerFlow (MIT).

Only tokenization, IDF and lexical overlap are used by the campus assistant.
See DeerFlow-LICENSE and the upstream revision in __init__.py.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from itertools import islice

try:
    import jieba
except ImportError:  # pragma: no cover - exercised via the tokenizer fallback
    jieba = None

_WORD_RE = re.compile(r"[a-zA-Z0-9_]+|[\u3400-\u4dbf\u4e00-\u9fff]+")

#: A token pair overlaps when the tokens are equal or one is a prefix of the
#: other (minimum 4 characters so short words do not over-match).
_PREFIX_MATCH_MIN_CHARS = 4

#: Limit the cost of token matching.
_SIMILARITY_TOKEN_BUDGET = 128
_TEXT_CHAR_BUDGET = 4096


def cjk_token(part: str) -> list[str]:
    """Character-level tokens for one unsegmented CJK run.

    Single characters stay single; longer runs become character bigrams.
    Shared with the FTS5 retrieval index so both strategies agree on Chinese.
    """
    if len(part) == 1:
        return [part]
    return [part[index : index + 2] for index in range(len(part) - 1)]


def iter_fallback_tokens(text: str) -> Iterator[str]:
    """Split text into words and CJK bigrams without jieba."""
    for match in _WORD_RE.finditer(text):
        part = match.group()
        if "\u3400" <= part[0] <= "\u9fff":
            yield from cjk_token(part)
        else:
            yield part


def tokenize(text: str, *, limit: int = _SIMILARITY_TOKEN_BUDGET) -> list[str]:
    """Tokenize at most 4096 characters, retaining 128 relevance tokens by default.

    Jieba tokens without a letter or digit are dropped and do not use the 128-token budget.

    Space-free CJK text without jieba falls back to character bigrams so
    Chinese queries still produce deterministic token overlap.
    """
    if not text:
        return []
    lowered = text[:_TEXT_CHAR_BUDGET].strip().lower()
    if jieba is not None:
        # jieba emits punctuation as standalone tokens; drop them like the
        # fallback does so they neither count as matches nor eat the budget.
        tokens = (token for token in jieba.cut(lowered) if any(char.isalnum() for char in token))
        return list(islice(tokens, limit))
    return list(islice(iter_fallback_tokens(lowered), limit))


def build_idf(corpus: list[list[str]]) -> dict[str, float]:
    """Smoothed inverse document frequency over a token corpus.

    Tokens shared by every document get the smallest weight (1.0); rarer
    tokens get larger weights. Tokens absent from the corpus are handled by
    ``lexical_relevance`` with the default weight.
    """
    document_count = len(corpus)
    if document_count == 0:
        return {}
    document_frequency: dict[str, int] = {}
    for tokens in corpus:
        for token in set(tokens):
            document_frequency[token] = document_frequency.get(token, 0) + 1
    return {
        token: math.log((document_count + 1) / (frequency + 1)) + 1.0
        for token, frequency in document_frequency.items()
    }


def lexical_relevance(
    query: str,
    content: str,
    *,
    idf: dict[str, float] | None = None,
    query_tokens: list[str] | None = None,
    content_tokens: list[str] | None = None,
) -> float:
    """IDF-weighted query coverage in ``[0, 1]``.

    A containment signal (whole query inside the content, or vice versa)
    contributes one matched unit so unsegmented text such as CJK
    content still scores above zero without a segmenter.
    """
    query_text = (query or "")[:_TEXT_CHAR_BUDGET].strip().lower()
    content_text = (content or "")[:_TEXT_CHAR_BUDGET].strip().lower()
    if not query_text or not content_text:
        return 0.0

    if query_tokens is None:
        query_tokens = tokenize(query_text)
    if content_tokens is None:
        content_tokens = tokenize(content_text)
    containment = (query_text in content_text) or (content_text in query_text)
    if not query_tokens and not containment:
        return 0.0

    weights = idf or {}
    content_set = set(content_tokens)
    prefix_buckets: dict[str, list[str]] = {}
    for content_token in content_set:
        if len(content_token) >= _PREFIX_MATCH_MIN_CHARS:
            prefix_buckets.setdefault(content_token[:_PREFIX_MATCH_MIN_CHARS], []).append(
                content_token
            )
    # Each distinct query token contributes its squared IDF at most once.
    # Compare the matched-query norm to the complete-query norm: repetition
    # cannot replace missing terms, and the result needs no clipping. The
    # norm ratio keeps useful partial matches competitive in confidence blends.
    matched_weight = total_weight = 1.0 if containment else 0.0
    for token in dict.fromkeys(query_tokens):
        weight = weights.get(token, 1.0) ** 2
        total_weight += weight
        # Sharing four characters only narrows the candidate set. Count a
        # match only when one complete token is a prefix of the other.
        if token in content_set or (
            len(token) >= _PREFIX_MATCH_MIN_CHARS
            and any(
                token.startswith(candidate) or candidate.startswith(token)
                for candidate in prefix_buckets.get(token[:_PREFIX_MATCH_MIN_CHARS], ())
            )
        ):
            matched_weight += weight
    return math.sqrt(matched_weight / total_weight) if total_weight > 0.0 else 0.0
