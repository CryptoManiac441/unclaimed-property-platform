"""
Strict Name Validation and Exact Matching Engine.

Rules enforced per specification:
1. Search query input is STRICTLY limited to First Name and Last Name (two non-empty
   alphabetic name inputs; no multi-word stuffing or empty fields).
2. Character wrap support: handles character/line wraps on first name and last name
   (e.g., soft hyphens, embedded newlines/carriage returns/tabs inside a wrapped
   name field, or wrapped hyphen-breaks such as "Jo\\nhn" -> "John").
3. Optional middle name or middle initial: candidate records may contain EITHER
   2 name tokens (First + Last) OR 3 name tokens (First + Middle Name/Initial + Last),
   in either "FIRST [MIDDLE] LAST" or "LAST, FIRST [MIDDLE]" format.
4. Mandatory exact match on First Name AND Last Name: regardless of whether a middle
   name/initial or character wrap is present, a record ONLY matches if its normalized
   First Name equals the exact query First Name AND its normalized Last Name equals
   the exact query Last Name. Partial matches (e.g., "Jon" vs "John", "Smithson" vs
   "Smith") or 4+ name records are strictly rejected.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional


_NAME_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z'\-]*$")
_WRAP_BREAK_RE = re.compile(r"(?:\u00ad|\-\s*[\r\n]+\s*|[\r\n]+)")
_GENERATIONAL_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}


@dataclass(frozen=True)
class ValidatedNameQuery:
    """Strictly validated 2-part (First Name + Last Name) search query."""

    first_name: str
    last_name: str

    @property
    def first_norm(self) -> str:
        return _normalize_single_token(self.first_name)

    @property
    def last_norm(self) -> str:
        return _normalize_single_token(self.last_name)

    @property
    def display_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


@dataclass(frozen=True)
class NameMatchResult:
    """Outcome of testing a candidate record name against a ValidatedNameQuery."""

    matched: bool
    normalized_candidate: str
    matched_first: str = ""
    matched_middle: str = ""
    matched_last: str = ""
    unwrapped_character_wrap: bool = False
    reason: str = ""


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _normalize_single_token(token: str) -> str:
    cleaned = _strip_accents(token).strip().strip(".,;:")
    return cleaned.upper()


def unwrap_character_wraps(raw_text: str) -> tuple[str, bool]:
    """
    Rejoin characters broken across lines/wraps inside a name string.

    Examples:
    - "Jo\\nhn Smith" -> ("John Smith", True)
    - "John\\r\\nSm-\\nith" -> ("John Smith", True)  (handles word wrap vs intra-word wrap)
    - "DOE,\\nJOHN A." -> ("DOE, JOHN A.", True)
    """
    if not raw_text:
        return "", False

    changed = False
    text = raw_text

    # Remove Unicode soft hyphens (\u00ad) and zero-width joiners/spaces
    cleaned_zw = re.sub(r"[\u00ad\u200b\u200c\u200d\ufeff]", "", text)
    if cleaned_zw != text:
        changed = True
        text = cleaned_zw

    # Rejoin hyphenated line-wraps like "Al-\nexander" -> "Alexander"
    rejoined_hyphen = re.sub(r"([A-Za-z])-\s*[\r\n]+\s*([A-Za-z])", r"\1\2", text)
    if rejoined_hyphen != text:
        changed = True
        text = rejoined_hyphen

    # Check remaining line breaks:
    # - After a comma or whitespace: it's a token separator ("DOE,\nJOHN" -> "DOE, JOHN")
    # - Directly between letters with no whitespace ("Jo\nhn" -> could be character wrap OR
    #   two fields concatenated with newline "John\nDoe"). We handle BOTH cleanly in matching!
    if "\n" in text or "\r" in text:
        changed = True

    return text, changed


def validate_name_input(first_name: str, last_name: str) -> ValidatedNameQuery:
    """
    Enforce that the user enters strictly ONE first name and ONE last name.
    Allows character wrap inside the input fields (which gets unwrapped), but
    rejects multiple space-separated names (e.g. middle names or extra words).
    """
    raw_first, _ = unwrap_character_wraps(first_name or "")
    raw_last, _ = unwrap_character_wraps(last_name or "")

    # Unwrap intra-word line breaks inside a single-field input
    unwrapped_first = re.sub(r"[\r\n\t]+", "", raw_first).strip()
    unwrapped_last = re.sub(r"[\r\n\t]+", "", raw_last).strip()

    if not unwrapped_first:
        raise ValueError("First Name is required.")
    if not unwrapped_last:
        raise ValueError("Last Name is required.")

    if len(unwrapped_first.split()) != 1:
        raise ValueError("First Name must be a single name only (no middle name or extra spaces).")
    if len(unwrapped_last.split()) != 1:
        raise ValueError("Last Name must be a single name only (no extra words or spaces).")

    if not _NAME_TOKEN_RE.match(_strip_accents(unwrapped_first)):
        raise ValueError("First Name must contain valid alphabetic name characters only.")
    if not _NAME_TOKEN_RE.match(_strip_accents(unwrapped_last)):
        raise ValueError("Last Name must contain valid alphabetic name characters only.")

    return ValidatedNameQuery(first_name=unwrapped_first, last_name=unwrapped_last)


def _extract_candidate_variants(candidate_raw: str) -> list[tuple[str, bool]]:
    """
    Produce canonical string interpretations for character-wrapped candidate names.
    For example:
    - "Jo\\nhn Smith" -> Variant A (join intra-word newline): "John Smith"
                         Variant B (newline as space): "Jo hn Smith"
    - "John\\nDoe"     -> Variant A (join): "JohnDoe"
                         Variant B (space): "John Doe"
    Both interpretations are evaluated deterministically against the exact query.
    """
    unwrapped, had_wrap = unwrap_character_wraps(candidate_raw)
    if not had_wrap:
        return [(unwrapped.strip(), False)]

    variants: list[tuple[str, bool]] = []
    # Variant 1: treat newline after comma/space as space, and letter\nletter as character-wrap join
    v_join = re.sub(r"([,\s])[\r\n]+", r"\1 ", unwrapped)
    v_join = re.sub(r"[\r\n]+", "", v_join)
    v_join = re.sub(r"\s+", " ", v_join).strip()
    variants.append((v_join, True))

    # Variant 2: treat every newline as a word separator (for multi-line "FIRST\nLAST" cells)
    v_space = re.sub(r"[\r\n]+", " ", unwrapped)
    v_space = re.sub(r"\s+", " ", v_space).strip()
    if v_space != v_join:
        variants.append((v_space, True))

    # Variant 3: selective unwrap where only first or last wrapped across lines in a 3-line cell
    # e.g. "Jo\nhn\nDoe" -> lines ["Jo", "hn", "Doe"] -> join adjacent pairs
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", unwrapped) if ln.strip()]
    if len(lines) >= 2:
        for i in range(len(lines) - 1):
            merged = lines[:i] + [lines[i] + lines[i + 1]] + lines[i + 2 :]
            v_merged = re.sub(r"\s+", " ", " ".join(merged)).strip()
            if all(v_merged != existing[0] for existing in variants):
                variants.append((v_merged, True))

    return variants


def _parse_tokens_from_variant(variant: str) -> Optional[tuple[str, str, str]]:
    """
    Parse a candidate name string into (first, middle, last) if and only if
    it contains 2 tokens (First, Last) or 3 tokens (First, Middle/Initial, Last).

    Supports:
    - "First Last"
    - "First M. Last" / "First Middle Last"
    - "Last, First"
    - "Last, First M." / "Last, First Middle"
    """
    if not variant:
        return None

    # Comma format: "LAST, FIRST [MIDDLE]"
    if "," in variant:
        parts = [p.strip() for p in variant.split(",") if p.strip()]
        if len(parts) != 2:
            return None
        last_part_tokens = [t.strip(".") for t in parts[0].split() if t.strip(".")]
        first_part_tokens = [t.strip(".") for t in parts[1].split() if t.strip(".")]

        # Strip optional trailing generational suffix if present in last/first part
        if len(first_part_tokens) > 1 and _normalize_single_token(first_part_tokens[-1]) in _GENERATIONAL_SUFFIXES:
            first_part_tokens = first_part_tokens[:-1]

        if len(last_part_tokens) != 1:
            return None
        if len(first_part_tokens) == 1:
            return (first_part_tokens[0], "", last_part_tokens[0])
        if len(first_part_tokens) == 2:
            return (first_part_tokens[0], first_part_tokens[1], last_part_tokens[0])
        return None

    # Standard space format: "FIRST [MIDDLE] LAST"
    tokens = [t.strip(".,;:") for t in variant.split() if t.strip(".,;:")]
    if len(tokens) == 2:
        return (tokens[0], "", tokens[1])
    if len(tokens) == 3:
        return (tokens[0], tokens[1], tokens[2])
    return None


def match_owner_name(
    query: ValidatedNameQuery,
    candidate_full_name: str,
    candidate_first_field: Optional[str] = None,
    candidate_middle_field: Optional[str] = None,
    candidate_last_field: Optional[str] = None,
) -> NameMatchResult:
    """
    Perform strict exact First + Last Name matching with character-wrap handling
    and optional middle name / middle initial (maximum 3 name tokens total).
    """
    # Path A: Structured fields provided by an API (first / middle / last separate)
    if candidate_first_field is not None and candidate_last_field is not None:
        f_raw, f_wrap = unwrap_character_wraps(candidate_first_field)
        l_raw, l_wrap = unwrap_character_wraps(candidate_last_field)
        m_raw, m_wrap = unwrap_character_wraps(candidate_middle_field or "")

        f_clean = re.sub(r"[\r\n\t]+", "", f_raw).strip()
        l_clean = re.sub(r"[\r\n\t]+", "", l_raw).strip()
        m_clean = re.sub(r"[\r\n\t]+", "", m_raw).strip().strip(".")

        # Handle case where API puts "First Middle" inside first_field
        f_tokens = [t.strip(".") for t in f_clean.split() if t.strip(".")]
        l_tokens = [t.strip(".") for t in l_clean.split() if t.strip(".")]
        m_tokens = [t.strip(".") for t in m_clean.split() if t.strip(".")]

        if len(f_tokens) == 2 and not m_tokens:
            f_clean, m_clean = f_tokens[0], f_tokens[1]
            f_tokens = [f_clean]
            m_tokens = [m_clean]

        total_tokens = len(f_tokens) + len(m_tokens) + len(l_tokens)
        if len(f_tokens) == 1 and len(l_tokens) == 1 and total_tokens in (2, 3):
            if (
                _normalize_single_token(f_tokens[0]) == query.first_norm
                and _normalize_single_token(l_tokens[0]) == query.last_norm
            ):
                norm_display = " ".join(p for p in [f_tokens[0], m_clean, l_tokens[0]] if p)
                return NameMatchResult(
                    matched=True,
                    normalized_candidate=norm_display,
                    matched_first=f_tokens[0],
                    matched_middle=m_clean,
                    matched_last=l_tokens[0],
                    unwrapped_character_wrap=(f_wrap or l_wrap or m_wrap),
                    reason="Exact structured First + Last name match",
                )
        # Fall through to full-name parsing if structured fields didn't match

    # Path B: Full name string (with character-wrap variants)
    if not candidate_full_name or not candidate_full_name.strip():
        return NameMatchResult(
            matched=False,
            normalized_candidate="",
            reason="Empty candidate name",
        )

    variants = _extract_candidate_variants(candidate_full_name)
    for variant, was_wrapped in variants:
        parsed = _parse_tokens_from_variant(variant)
        if parsed is None:
            continue
        c_first, c_middle, c_last = parsed
        if (
            _normalize_single_token(c_first) == query.first_norm
            and _normalize_single_token(c_last) == query.last_norm
        ):
            norm_display = " ".join(p for p in [c_first, c_middle, c_last] if p)
            return NameMatchResult(
                matched=True,
                normalized_candidate=norm_display,
                matched_first=c_first,
                matched_middle=c_middle,
                matched_last=c_last,
                unwrapped_character_wrap=was_wrapped,
                reason="Exact First + Last name match"
                + (" (with middle name/initial)" if c_middle else "")
                + (" (unwrapped character wrap)" if was_wrapped else ""),
            )

    return NameMatchResult(
        matched=False,
        normalized_candidate=variants[0][0] if variants else candidate_full_name.strip(),
        reason="Does not exactly match First Name and Last Name (max 3 name tokens)",
    )
