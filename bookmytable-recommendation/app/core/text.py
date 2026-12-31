"""Small text/date helpers shared by the API, AI workflow, retrieval and evaluation."""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Iterable

CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
WHITESPACE_RE = re.compile(r"\s+")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
APPLICATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
OBJECT_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def clean_text(value: Any, *, max_length: int = 500) -> str:
    """Strip control characters, collapse whitespace and cap length."""
    if value is None:
        return ""
    text = CONTROL_CHARS_RE.sub(" ", str(value))
    text = WHITESPACE_RE.sub(" ", text).strip()
    if max_length and len(text) > max_length:
        text = text[: max(0, max_length - 1)].rstrip() + "…"
    return text


def clean_message(value: Any, *, max_length: int = 2000) -> str:
    if value is None:
        return ""
    text = CONTROL_CHARS_RE.sub("", str(value))
    return text.strip()[:max_length]


def escape_regex(value: str) -> str:
    return re.escape(str(value))


def normalize_key(value: str) -> str:
    return WHITESPACE_RE.sub(" ", CONTROL_CHARS_RE.sub("", str(value))).strip().lower()


def dedupe_ci(values: Iterable[str], *, limit: int = 12, max_len: int = 60) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for raw in values or []:
        text = clean_text(raw, max_length=max_len)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        output.append(text)
        if len(output) >= limit:
            break
    return output


def is_valid_date(value: Any) -> bool:
    if not isinstance(value, str) or not DATE_RE.match(value.strip()):
        return False
    try:
        date.fromisoformat(value.strip())
        return True
    except ValueError:
        return False


def normalize_time(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = TIME_RE.match(value.strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    return f"{hour:02d}:{minute:02d}"


def minutes_from_hhmm(value: str) -> int | None:
    match = TIME_RE.match(str(value or "").strip())
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Ambience / facility / food soft-preference keyword groups. These are used
# only to score trusted restaurant text and to decide whether semantic RAG is
# worth running; they never create restaurant facts on their own.
SOFT_KEYWORD_GROUPS: dict[str, tuple[str, ...]] = {
    "peaceful": ("peaceful", "quiet", "calm", "serene", "relaxing", "relaxed", "tranquil"),
    "romantic": ("romantic", "candlelight", "intimate", "date night", "couple", "cozy"),
    "family": ("family", "kid", "kids", "child", "children", "family-friendly", "family friendly"),
    "fun": ("lively", "party", "fun", "energetic", "vibrant", "music"),
    "outdoor": ("outdoor", "rooftop", "terrace", "garden", "al fresco", "balcony"),
    "fine_dining": ("fine dining", "fine-dining", "premium", "luxury", "elegant", "upscale"),
    "casual": ("casual", "comfort", "cosy", "cozy"),
    "luxury": ("luxury", "premium", "elegant", "upscale", "exclusive"),
    "vegetarian": ("vegetarian", "veg", "vegan", "jain", "plant-based", "pure veg"),
    "vegan": ("vegan", "plant-based"),
    "jain": ("jain",),
    "gluten_free": ("gluten-free", "gluten free"),
    "parking": ("parking", "valet"),
    "wifi": ("wifi", "wi-fi"),
    "bar": ("bar", "cocktail", "drinks", "mocktail"),
    "buffet": ("buffet", "thali", "unlimited"),
    "dessert": ("dessert", "cake", "bakery", "sweet"),
    "breakfast": ("breakfast", "brunch"),
    "seafood": ("seafood", "fish", "prawn", "crab"),
    "pizza": ("pizza", "pasta", "italian"),
    "biryani": ("biryani", "mughlai", "kebab", "tandoor"),
    "chinese": ("chinese", "noodle", "manchurian", "asian"),
    "south_indian": ("south indian", "dosa", "idli", "uttapam"),
    "north_indian": ("north indian", "curry", "naan", "paneer", "dal"),
    "fast_food": ("fast food", "burger", "pizza", "sandwich", "wrap"),
    "healthy": ("healthy", "salad", "bowl", "grilled"),
}


def keyword_groups_for(terms: Iterable[str]) -> list[tuple[str, ...]]:
    """Expand user soft-preference terms into synonym groups for scoring."""
    groups: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for raw in terms or []:
        term = normalize_key(raw)
        if not term or term in seen:
            continue
        seen.add(term)
        if term in SOFT_KEYWORD_GROUPS:
            groups.append(SOFT_KEYWORD_GROUPS[term])
            continue
        # Multi-word phrase such as "family friendly" or "pet friendly"
        tokens = [token for token in re.split(r"[^a-z0-9]+", term) if token]
        if not tokens:
            continue
        for key, synonyms in SOFT_KEYWORD_GROUPS.items():
            if key == term or term in synonyms or any(token == syn for token in tokens for syn in synonyms if len(syn) > 2):
                groups.append(synonyms)
                seen.add(key)
                break
        else:
            groups.append((term,))
    return groups


def text_matches_any(text: str, synonyms: Iterable[str]) -> bool:
    haystack = f" {normalize_key(text)} "
    for synonym in synonyms:
        needle = normalize_key(synonym)
        if not needle:
            continue
        if len(needle) <= 3:
            if re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack):
                return True
        elif needle in haystack:
            return True
    return False


def mask_correlation_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if SAFE_ID_RE.match(text):
        return text
    return None
