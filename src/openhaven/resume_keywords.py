from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any


MAX_RESUME_KEYWORDS = 8
_TECH_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_+#.-]{1,23}")


def evidence_keywords(values: Any, evidence: str) -> list[str]:
    if not isinstance(values, list):
        return []
    keywords = []
    for value in values[:MAX_RESUME_KEYWORDS]:
        if not isinstance(value, str):
            continue
        term = value.strip()
        if 2 <= len(term) <= 24 and term in evidence and any(char.isalpha() for char in term) and term.isprintable():
            keywords.append(term)
    return list(dict.fromkeys(keywords))[:2]


def reviewed_keywords(report: dict[str, Any], *, legacy: bool = False) -> list[str]:
    keywords = []
    for match in report.get("checks", {}).get("match", {}).get("matched", []):
        evidence = match["evidence"]
        words = evidence_keywords(match.get("keywords"), evidence)
        if not words and legacy:
            requirement = match["requirement"]
            tokens = set(_TECH_WORD.findall(requirement))
            shared = [word for word in _TECH_WORD.findall(evidence) if word in tokens]
            quote = evidence.strip(" ，。；、：,.!?")
            words = evidence_keywords(shared or ([quote] if quote in requirement else []), evidence)
        keywords.extend(words)
    return list(dict.fromkeys(keywords))[:MAX_RESUME_KEYWORDS]


def keyword_pattern(keywords: list[str]) -> re.Pattern[str] | None:
    terms = []
    for term in sorted(dict.fromkeys(keywords), key=len, reverse=True):
        left = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", term) else ""
        right = r"(?![A-Za-z0-9_])" if re.search(r"[A-Za-z0-9_+#]$", term) else ""
        terms.append(left + re.escape(term) + right)
    return re.compile("|".join(terms)) if terms else None


def keyword_runs(text: str, pattern: re.Pattern[str] | None) -> Iterator[tuple[str, bool]]:
    offset = 0
    if pattern:
        for match in pattern.finditer(text):
            if match.start() > offset:
                yield text[offset:match.start()], False
            yield match[0], True
            offset = match.end()
    if offset < len(text):
        yield text[offset:], False
