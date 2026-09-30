"""Deterministic extraction of verifiable claims from model-generated prose.

The publication gate can only reject unsupported claims if those claims exist as
discrete objects.  Models emit prose, so this module owns the single conversion
step: split an answer into sentence-level :class:`AgentClaim` objects, attach the
evidence/citation identifiers the model declared, and read out every number and
metric key the sentence asserts.

Everything here is deterministic — no model call, no clock, no randomness — so a
given answer always yields the same claims and the same verification verdict.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .verifier import AgentClaim

# Sentence terminators used by both Chinese and English prose.  A trailing
# separator is kept with its sentence so the claim text stays readable in logs.
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")

# Numbers as they appear in prose: 87%, 12.5, 3, 1,200.  A leading character is
# forbidden so identifiers such as "E-abc123" or "job-4" do not leak numbers.
_NUMBER = re.compile(r"(?<![A-Za-z0-9_-])[-+]?\d+(?:,\d{3})*(?:\.\d+)?%?")

# A small, explicit vocabulary of metric keys the system actually computes.  A
# sentence is treated as a metric claim only when it names one of these; free
# prose stays an OBSERVATION and is checked by the textual rules instead.
_METRIC_KEYS: tuple[tuple[str, str], ...] = (
    ("举手率", "hand_raise_rate"),
    ("hand raise rate", "hand_raise_rate"),
    ("hand_raise_rate", "hand_raise_rate"),
    ("读写可见率", "reading_or_writing_rate"),
    ("reading or writing rate", "reading_or_writing_rate"),
    ("reading_or_writing_rate", "reading_or_writing_rate"),
    ("小组讨论可见率", "group_discussion_rate"),
    ("group discussion rate", "group_discussion_rate"),
    ("group_discussion_rate", "group_discussion_rate"),
    ("站立率", "standing_rate"),
    ("standing rate", "standing_rate"),
    ("standing_rate", "standing_rate"),
    ("专注率", "focus_rate"),
    ("focus rate", "focus_rate"),
    ("focus_rate", "focus_rate"),
    ("可见人数", "visible_person_count"),
    ("visible person count", "visible_person_count"),
    ("visible_person_count", "visible_person_count"),
    ("参与率", "participation_rate"),
    ("participation rate", "participation_rate"),
    ("participation_rate", "participation_rate"),
)


def extract_numbers(text: str) -> list[float]:
    """Return every number asserted in ``text`` as a float.

    Percent signs are stripped: a claim saying "87%" asserts the value 87, which
    is how the deterministic metric layer stores it.
    """

    numbers: list[float] = []
    for raw in _NUMBER.findall(text):
        cleaned = raw.replace(",", "").rstrip("%")
        try:
            numbers.append(float(cleaned))
        except ValueError:
            continue
    return numbers


def detect_metric_key(text: str) -> str | None:
    """Return the canonical metric key named in ``text``, if any."""

    lowered = text.casefold()
    for token, key in _METRIC_KEYS:
        if token.casefold() in lowered:
            return key
    return None


#: Vocabulary that promotes a sentence from a segment observation to a
#: whole-lesson assertion.  A single camera frame or one sampled clip cannot
#: support these, so the gate must see them or the scope check is dead code.
#: Kept in this module (rather than the verifier) because deciding *scope* is a
#: property of the sentence, exactly like deciding its numbers or metric key.
_LESSON_SCOPE_TOKENS: tuple[str, ...] = (
    "整节课",
    "整堂课",
    "整节课下来",
    "全课时",
    "全课",
    "本节课",
    "这节课",
    "本课堂",
    "整节",
    "全程",
    "自始至终",
    "从头到尾",
    "整个课堂",
    "整节课中",
    "whole lesson",
    "entire lesson",
    "whole class period",
    "throughout the lesson",
    "during the whole",
    "the entire class",
)


def detect_scope(text: str) -> str:
    """Return ``"lesson"`` when ``text`` asserts something about a whole lesson.

    Defaults to ``"segment"``.  This is a *positive* detection on purpose: a
    sentence is only escalated when it explicitly claims whole-lesson coverage,
    never merely because it lacks a temporal qualifier.  Escalation is what lets
    the verifier reject an image-mode answer that generalises one frame to the
    whole class period.
    """

    lowered = text.casefold()
    for token in _LESSON_SCOPE_TOKENS:
        if token.casefold() in lowered:
            return "lesson"
    return "segment"


def split_sentences(text: str) -> list[str]:
    """Split prose into sentences, dropping fragments that carry no content."""

    if not text or not text.strip():
        return []
    parts = [part.strip() for part in _SENTENCE_SPLIT.split(text)]
    return [part for part in parts if part and not part.isspace()]


def claims_from_answer(
    answer: str,
    *,
    evidence_ids: Iterable[str] = (),
    citation_ids: Iterable[str] = (),
    mode: str = "video",
    claim_prefix: str = "C",
) -> list[AgentClaim]:
    """Convert one model answer into sentence-level verifiable claims.

    The model declares which evidence and citation identifiers it used for the
    whole answer; those are attached to every sentence because neither the local
    model nor the response schema attributes them per sentence.  This is the
    conservative choice: a sentence inherits the full declared support, so any
    problem with that support is reported rather than hidden.

    ``scope`` is detected per sentence (see :func:`detect_scope`).  A sentence
    that explicitly asserts whole-lesson coverage becomes a ``lesson`` claim —
    that is the only thing an image-mode answer cannot support — while an
    ordinary sentence stays ``segment``.
    """

    evidence = [str(item) for item in evidence_ids if str(item).strip()]
    citations = [str(item) for item in citation_ids if str(item).strip()]
    claims: list[AgentClaim] = []
    for index, sentence in enumerate(split_sentences(answer)):
        metric_key = detect_metric_key(sentence)
        # A sentence that names a registered metric is a METRIC claim; anything
        # else is an OBSERVATION whose support is checked by the textual rules.
        kind = "METRIC" if metric_key else "OBSERVATION"
        claims.append(
            AgentClaim(
                claim_id=f"{claim_prefix}{index + 1}",
                text=sentence,
                kind=kind,
                evidence_ids=list(evidence),
                citation_ids=list(citations),
                numbers=extract_numbers(sentence),
                scope=detect_scope(sentence),
                metric_key=metric_key,
            )
        )
    return claims
