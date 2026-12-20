"""Deterministic name matching for small catalogs (lab tests, imaging).

Tries, in order: exact match on code, name or alias; a catalog name or alias
that appears whole inside the query ("price of lipid profile"); query words
that all appear in a name or alias; then fuzzy spelling similarity for
typos ("lipd profle"). With a few hundred rows this runs in Python, which
keeps it identical on Postgres and SQLite and easy to debug.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Generic, TypeVar

T = TypeVar("T")

_FILLER = frozenset(
    """
    a an the of for to is are do does i my me need much how what price cost
    rate charges fee test tests scan scans kya hai ka ki ke ko mein main
    please tell about want get done can you
    """.split()
)


def normalize(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text.casefold()))


@dataclass(frozen=True)
class CatalogMatch(Generic[T]):
    item: T
    score: float
    match: str  # "exact", "contains", "words" or "fuzzy"


def _score(query: str, query_words: set[str], candidate: str) -> tuple[float, str]:
    if not candidate:
        return 0.0, ""
    if query == candidate:
        return 1.0, "exact"
    candidate_words = candidate.split()
    if len(candidate) >= 3 and f" {candidate} " in f" {query} ":
        return 0.9, "contains"
    if query_words and query_words <= set(candidate_words):
        return 0.8, "words"
    ratio = SequenceMatcher(None, query, candidate).ratio()
    return ratio * 0.85, "fuzzy"


def match_catalog(
    query: str,
    items: Iterable[T],
    names: Callable[[T], Sequence[str]],
    *,
    limit: int = 5,
    min_score: float = 0.6,
) -> list[CatalogMatch[T]]:
    normalized = normalize(query)
    if not normalized:
        return []
    query_words = {word for word in normalized.split() if word not in _FILLER}
    matches: list[CatalogMatch[T]] = []
    for item in items:
        best = (0.0, "")
        for name in names(item):
            best = max(best, _score(normalized, query_words, normalize(name)))
        if best[0] >= min_score:
            matches.append(CatalogMatch(item=item, score=round(best[0], 3), match=best[1]))
    matches.sort(key=lambda match: -match.score)
    if matches and matches[0].match == "exact":
        matches = [match for match in matches if match.match == "exact"]
    return matches[:limit]
