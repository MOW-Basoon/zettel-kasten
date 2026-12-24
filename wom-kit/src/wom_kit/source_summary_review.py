"""Private, local hints for comparing a plain-text source and its summary.

Only exact sentence extraction is mechanically observable. A changed detail in
an otherwise matching claim is a reason to inspect it, never proof of error.
This module does not authenticate sources, grant approval, or return text.
"""

from __future__ import annotations

import re
from typing import Any


# Keep the preview bounded even for long transcripts or malformed input.
_MAX_SOURCE = 512 * 1024
_MAX_SUMMARY = 64 * 1024
_MAX_CLAIM = 2048
_BOUNDARY = re.compile(r"(?<=[.!?。！？])\s+")
_ABBREVIATION = re.compile(
    r"\b(?:mr|ms|mrs|dr|prof|etc|vs|e\.g|i\.e|[a-z]|"
    r"jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.$", re.I
)
_DATE = re.compile(
    r"(?<!\d)(\d{4})[-./년]\s*(\d{1,2})[-./월]\s*(\d{1,2})(?!\d)일?"
)
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_NAMED_DATE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I | re.ASCII
)
_NUMBER = re.compile(
    r"(?<!\d)([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?:\s*([천만억])(?=\s*(?:원|명|개)))?(?:\s*(원|명|개|%))?"
)
# Limit person comparisons to explicit assignments. Never infer identity from
# the presence of a capitalized word alone.
_ASSIGNMENT = re.compile(
    r"(?:담당자?|책임자)(?:는|은)?(?:\s*[:：]\s*|\s+)"
    r"([가-힣]{2,4}?)(?:입니다|이다|다)?(?![가-힣])"
    r"|([가-힣]{2,4}?)[이가]\s+담당"
    r"|(?i:\b(?:owner|assigned to|assignee|lead)(?:\s*:\s*|\s+(?:is\s+)?))"
    r"([A-Z][a-z]+)\b"
    r"|\b([A-Z][a-z]+)(?=\s+(?:is responsible for|will lead|will handle)\b)"
)
_NEGATIVE = re.compile(
    r"\b(?:not|never|no|cannot)\b|n['’]t\b|"
    r"(?:하|되)?지\s*(?:않|못)[가-힣]*|아니(?:다|었다|에요|었[가-힣]*|라)|"
    r"없(?:다|었다|습니다)|미(?=승인|확정)|(?<![가-힣])안(?=\s)"
)
_PENDING = re.compile(
    r"\b(?:under review|under consideration|proposed|pending|tentative)\b|"
    r"(?:검토|논의|심사|협의)\s*중[가-힣]*|(?:승인|확정)?\s?예정[가-힣]*"
)
_FINAL = re.compile(
    r"\b(?:approved|confirmed|finali[sz]ed)\b|"
    r"(?:확정|승인)(?:됐다|했다|되었다|되었[가-힣]*|합니다|됐[가-힣]*|이다|입니다|함|됨)?"
)
_AUXILIARY = re.compile(
    r"\b(?:the|a|an|is|are|was|were|has|have|been|being|be|yet)\b|"
    r"(?:했다|하였다|됐다|되었다|있었다|있다|입니다|이다|습니다)(?![가-힣])"
)
_PARTICLE = re.compile(r"(?<=[가-힣])(?:으로|은|는|이|가|을|를|로)$")


def _sentences(text: str, limit: int) -> list[str]:
    """Avoid treating a line wrap, initial or common title as a sentence end."""
    sentences = []
    start = 0
    for match in _BOUNDARY.finditer(text):
        if _ABBREVIATION.search(text, max(start, match.start() - 8), match.start()):
            continue
        # Dates can contain spaces after dots, e.g. 2026. 12. 24.
        if (
            text[match.start() - 1] == "."
            and match.start() >= 2 and text[match.start() - 2].isdigit()
            and text[match.end()].isdigit()
        ):
            continue
        sentences.append(text[start:match.start()])
        if len(sentences) >= limit:
            return []
        start = match.end()
    sentences.append(text[start:])
    return sentences


def _quantity(match: re.Match[str]) -> str:
    raw, scale, unit = match.groups()
    whole, _, fraction = raw.replace(",", "").partition(".")
    places = {None: 0, "천": 3, "만": 4, "억": 8}[scale]
    digits = whole.lstrip("+-") + fraction.ljust(places, "0")
    split = len(whole.lstrip("+-")) + places
    value = (digits[:split].lstrip("0") or "0") + "." + digits[split:].rstrip("0")
    return ("-" if raw.startswith("-") else "") + value + (unit or "")


def _claim(sentence: str) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """Match only a single claim with a stable subject and unambiguous details."""
    if len(sentence) > _MAX_CLAIM:
        return None
    # A Markdown heading often precedes the first claim without a full
    # stop. Strip it only for hint matching, never for exact extraction.
    sentence = re.sub(r"^#{1,6}[ \t]+[^\n]+\n\s*", "", sentence)
    facts: dict[str, str] = {}
    dates = _DATE.findall(sentence)
    text = _DATE.sub(" ", sentence)
    for month, day, year in _NAMED_DATE.findall(text):
        dates.append((year, str(_MONTHS.index(month[:3].lower()) + 1), day))
    text = _NAMED_DATE.sub(" ", text)
    numbers = list(_NUMBER.finditer(text))
    people = _ASSIGNMENT.findall(text)
    if max(len(dates), len(numbers), len(people)) > 1:
        return None
    if dates:
        facts["date_changed"] = "-".join(part.zfill(2) for part in dates[0])
    if numbers:
        facts["number_changed"] = _quantity(numbers[0])
    if people:
        facts["person_changed"] = "".join(people[0])
    text = _NUMBER.sub(" ", text)
    text = _ASSIGNMENT.sub(" assignment ", text).casefold()
    text, negatives = _NEGATIVE.subn(" ", text)
    text, pending = _PENDING.subn(" ", text)
    text, final = _FINAL.subn(" ", text)
    if negatives > 1 or pending + final > 1:
        return None
    facts["negation_changed"] = "negative" if negatives else "positive"
    if pending or final:
        facts["status_changed"] = "pending" if pending else "final"

    words = re.findall(r"\w+", _AUXILIARY.sub(" ", text))
    subject = tuple(
        _PARTICLE.sub("", word) for word in words
        if word not in {"은", "는", "이", "가", "을", "를", "으로", "로"}
    )
    return (subject, facts) if subject else None


def compare_summary(source: str, summary: str) -> dict[str, Any]:
    """Return text-free evidence, with one-based summary sentence positions.

    extractive_match means complete sentences copied in source order. Otherwise
    needs_review identifies specific possible differences and requires_context
    leaves paraphrases or unsupported input for contextual review. No state
    asserts semantic equivalence or replaces the publication review.
    """
    unknown = {"state": "requires_context", "findings": []}
    if (
        len(source) > _MAX_SOURCE or len(summary) > _MAX_SUMMARY
        or "\x00" in source or "\x00" in summary
        or not source.strip() or not summary.strip()
    ):
        return unknown
    original = _sentences(source.strip(), 8192)
    claims = _sentences(summary.strip(), 256)
    if not original or not claims:
        return unknown
    remaining = iter(original)
    if all(
        sentence.endswith((".", "!", "?", "。", "！", "？"))
        and any(ch.isalnum() for ch in sentence)
        and sentence in remaining
        for sentence in claims
    ):
        return {"state": "extractive_match", "findings": []}

    # A shared subject with competing details is ambiguous. Do not pick the
    # closest sentence or compare a number against all numbers in the file.
    index: dict[tuple[str, ...], dict[str, str] | None] = {}
    for sentence in original:
        claim = _claim(sentence)
        if claim:
            subject, facts = claim
            if index.setdefault(subject, facts) != facts:
                index[subject] = None

    findings = []
    for position, sentence in enumerate(claims, 1):
        claim = _claim(sentence)
        if not claim:
            continue
        subject, facts = claim
        previous = index.get(subject)
        if not previous:
            continue
        # "Pending" and "not approved" could describe the same situation.
        if (
            previous.get("status_changed") != facts.get("status_changed")
            and previous["negation_changed"] != facts["negation_changed"]
        ):
            continue
        for code, value in facts.items():
            if code in previous and previous[code] != value:
                findings.append({"code": code, "sentence": position})
    return {"state": "needs_review", "findings": findings} if findings else unknown
