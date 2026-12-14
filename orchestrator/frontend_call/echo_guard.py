"""High-confidence self-echo filter for /call transcripts (STT, before LLM).

Speakerphone barge-in can let the Agent's own tail playback leak through the
physical layer into STT. The transcript is then a fragment of what the Agent
just spoke, not a user request. This module answers one bounded question:
given a transcript and what the Agent actually spoke, is this transcript a
fragment of the Agent's speech? Short user replies (<=3 CJK chars or <=2
Latin words) and explicit interruption words always pass.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterable

_EXPLICIT_INTERRUPT = frozenset(
    {
        "停",
        "停下",
        "停止",
        "等等",
        "等一下",
        "等会",
        "别说了",
        "打断",
        "不对",
        "不是",
        "慢着",
        "慢点",
        "闭嘴",
        "安静",
        "stop",
        "wait",
        "hold",
        "holdon",
        "pause",
        "cancel",
        "quiet",
        "shutup",
    }
)

_NORMALIZE = re.compile(
    "[^"
    "\u4e00-\u9fff"
    "\uf900-\ufaff"
    "\u3400-\u4dbf"
    "\u3040-\u30ff"
    "0-9a-z"
    "]",
    re.UNICODE,
)
_CJK_RE = re.compile("[\u4e00-\u9fff\uf900-\ufaff\u3400-\u4dbf\u3040-\u30ff]")
_LATIN_WORD_RE = re.compile("[0-9a-z]+")

MIN_CJK_CHARS = 4
MIN_LATIN_WORDS = 3
MAX_REFERENCE_CHARS = 32
LONGEST_COMMON_RATIO = 0.85
LONGEST_COMMON_MIN_CHARS = 4
MAX_REFERENCE_TEXT_CHARS = 1000


def normalize_transcript(text: str) -> str:
    """Lowercase and keep only letters/digits from the scripts we care about."""
    return _NORMALIZE.sub("", text.casefold())


def _latin_words(text: str) -> list[str]:
    return _LATIN_WORD_RE.findall(text.casefold())


def is_self_echo_transcript(text: str, reference_texts: Iterable[str]) -> bool:
    """True only when `text` is a high-confidence fragment of Agent speech.

    Conservative on purpose:
    - Explicit interruption words always pass.
    - Pure CJK/kana <=3 chars or pure Latin <=2 words always pass (protects
      short user replies like "下周三？", "Yes", "Next week?").
    - Pure Latin matches on word boundaries so "Yes" never matches "Yesterday".
    - CJK/mixed (>=4 chars) matches contiguous substring (<=32 chars) or
      longest common run >=85%.
    """
    raw = text or ""
    norm_text = normalize_transcript(raw)
    if not norm_text:
        return False
    if norm_text in _EXPLICIT_INTERRUPT:
        return False

    cjk_count = len(_CJK_RE.findall(raw))
    latin_words = _latin_words(raw)
    pure_latin = cjk_count == 0 and bool(latin_words)

    if pure_latin:
        if len(latin_words) < MIN_LATIN_WORDS:
            return False
        joined_words = " ".join(latin_words)
        padded_words = f" {joined_words} "
        for reference in reference_texts or ():
            if not isinstance(reference, str):
                continue
            ref_words = _latin_words(reference[:MAX_REFERENCE_TEXT_CHARS])
            if not ref_words:
                continue
            padded_ref = f" {' '.join(ref_words)} "
            if padded_words in padded_ref:
                return True
        return False

    if len(norm_text) < MIN_CJK_CHARS:
        return False

    for reference in reference_texts or ():
        if not isinstance(reference, str):
            continue
        norm_ref = normalize_transcript(reference[:MAX_REFERENCE_TEXT_CHARS])
        if not norm_ref:
            continue
        if len(norm_text) <= MAX_REFERENCE_CHARS and norm_text in norm_ref:
            return True
        if len(norm_text) >= LONGEST_COMMON_MIN_CHARS:
            match = SequenceMatcher(
                None, norm_ref, norm_text, autojunk=False
            ).find_longest_match(0, len(norm_ref), 0, len(norm_text))
            if (
                match.size >= LONGEST_COMMON_MIN_CHARS
                and match.size / len(norm_text) >= LONGEST_COMMON_RATIO
            ):
                return True
    return False
