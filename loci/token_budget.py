"""Layer 1 zero-dependency (stdlib-only) token estimator and token-budget truncation utilities.

Provides conservative script-class weighted token estimation tuned to avoid under-counting
mixed Korean / English / CJK / code prompts across BPE and SentencePiece tokenizers without
shipping external tokenizer dependencies.

NOTE: Never inject fake padding tokens to satisfy provider prefix-cache minimums; use
`evaluate_cache_thresholds()` strictly as observational metadata.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from .prompt_lint import PROTECTED_ANCHOR_HEADERS, TRUNCATION_DROP_PRIORITY, parse_h1_sections

TOKEN_ESTIMATOR_VERSION = "loci-charclass-v1"
DEFAULT_SAFETY_MARGIN = 1.10
DEFAULT_DOS_CHAR_CEILING = 32000
CACHE_MIN_TOKEN_THRESHOLDS: Tuple[int, ...] = (1024, 2048, 4096)

# Conservative raw tokens-per-character weights (before safety_margin)
_WEIGHT_HANGUL_SYLLABLE = 0.85
_WEIGHT_HANGUL_JAMO = 1.10
_WEIGHT_CJK = 1.00
_WEIGHT_ASCII_ALPHA = 0.25
_WEIGHT_ASCII_DIGIT = 0.35
_WEIGHT_NEWLINE = 0.50
_WEIGHT_WHITESPACE = 0.20
_WEIGHT_PUNCT_CODE = 0.45
_WEIGHT_HIGH_UNICODE = 2.20
_WEIGHT_OTHER_UNICODE = 0.90

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？\n])\s+")


def _classify_char_weight(ch: str) -> Tuple[str, float]:
    cp = ord(ch)
    if ch == "\n":
        return "whitespace", _WEIGHT_NEWLINE
    if ch in " \t\r":
        return "whitespace", _WEIGHT_WHITESPACE
    if 0xAC00 <= cp <= 0xD7A3:
        return "hangul", _WEIGHT_HANGUL_SYLLABLE
    if (0x1100 <= cp <= 0x11FF) or (0x3130 <= cp <= 0x318F):
        return "hangul_jamo", _WEIGHT_HANGUL_JAMO
    if (
        (0x4E00 <= cp <= 0x9FFF)
        or (0x3400 <= cp <= 0x4DBF)
        or (0x3040 <= cp <= 0x30FF)
        or (0x3000 <= cp <= 0x303F)
        or (0xFF00 <= cp <= 0xFFEF)
    ):
        return "cjk", _WEIGHT_CJK
    if cp > 0xFFFF:
        return "emoji_high", _WEIGHT_HIGH_UNICODE
    if cp < 0x80:
        if (0x41 <= cp <= 0x5A) or (0x61 <= cp <= 0x7A):
            return "ascii_alpha", _WEIGHT_ASCII_ALPHA
        if 0x30 <= cp <= 0x39:
            return "ascii_digit", _WEIGHT_ASCII_DIGIT
        return "punct_code", _WEIGHT_PUNCT_CODE
    return "other_unicode", _WEIGHT_OTHER_UNICODE


def estimate_tokens_detail(
    text: str,
    *,
    safety_margin: float = DEFAULT_SAFETY_MARGIN,
) -> Dict[str, Any]:
    """Returns conservative token estimate plus script-class breakdown metadata."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    margin = max(1.0, min(1.5, float(safety_margin)))
    if not normalized:
        return {
            "tokens": 0,
            "raw_estimate": 0.0,
            "chars": 0,
            "safety_margin": margin,
            "estimator": TOKEN_ESTIMATOR_VERSION,
            "classes": {},
        }

    counts: Dict[str, int] = {}
    raw_total = 0.0
    for ch in normalized:
        cls_name, w = _classify_char_weight(ch)
        counts[cls_name] = counts.get(cls_name, 0) + 1
        raw_total += w

    # Account for minimal markdown/structural boundary overhead on short non-empty strings
    estimated = max(1, int(math.ceil(raw_total * margin)))
    return {
        "tokens": estimated,
        "raw_estimate": round(raw_total, 2),
        "chars": len(normalized),
        "safety_margin": margin,
        "estimator": TOKEN_ESTIMATOR_VERSION,
        "classes": counts,
    }


def estimate_tokens(
    text: str,
    *,
    safety_margin: float = DEFAULT_SAFETY_MARGIN,
) -> int:
    """Fast conservative token count estimate using stdlib-only script weights."""
    return int(estimate_tokens_detail(text, safety_margin=safety_margin)["tokens"])


def evaluate_cache_thresholds(tokens: int) -> Dict[str, bool]:
    """Reports observational prefix-cache minimum threshold readiness (zero padding)."""
    val = max(0, int(tokens))
    return {str(th): val >= th for th in CACHE_MIN_TOKEN_THRESHOLDS}


def _trim_single_chunk_to_tokens(
    text: str,
    max_tokens: int,
    *,
    safety_margin: float,
) -> str:
    """Binary-searches the longest prefix of `text` fitting within `max_tokens`."""
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text, safety_margin=safety_margin) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = text[:mid].rstrip()
        if not cand:
            lo = mid + 1
            continue
        if estimate_tokens(cand, safety_margin=safety_margin) <= max_tokens:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def truncate_text_to_tokens(
    text: str,
    max_tokens: int,
    *,
    safety_margin: float = DEFAULT_SAFETY_MARGIN,
    hard_char_cap: Optional[int] = DEFAULT_DOS_CHAR_CEILING,
    ellipsis: str = "",
) -> Dict[str, Any]:
    """Truncates text to `max_tokens` preferring newline/sentence boundaries."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    orig_chars = len(normalized)
    orig_tokens = estimate_tokens(normalized, safety_margin=safety_margin)
    if not normalized:
        return {
            "text": "",
            "truncated": False,
            "original_chars": 0,
            "final_chars": 0,
            "original_tokens": 0,
            "final_tokens": 0,
            "estimator": TOKEN_ESTIMATOR_VERSION,
        }

    working = normalized
    char_capped = False
    if hard_char_cap is not None and hard_char_cap > 0 and len(working) > int(hard_char_cap):
        working = working[: int(hard_char_cap)].rstrip()
        char_capped = True

    safe_budget = max(0, int(max_tokens))
    if safe_budget > 0 and estimate_tokens(working, safety_margin=safety_margin) <= safe_budget:
        final_tokens = estimate_tokens(working, safety_margin=safety_margin)
        return {
            "text": working,
            "truncated": char_capped,
            "original_chars": orig_chars,
            "final_chars": len(working),
            "original_tokens": orig_tokens,
            "final_tokens": final_tokens,
            "estimator": TOKEN_ESTIMATOR_VERSION,
        }

    if safe_budget <= 0:
        return {
            "text": "",
            "truncated": True,
            "original_chars": orig_chars,
            "final_chars": 0,
            "original_tokens": orig_tokens,
            "final_tokens": 0,
            "estimator": TOKEN_ESTIMATOR_VERSION,
        }

    ell_tokens = estimate_tokens(ellipsis, safety_margin=safety_margin) if ellipsis else 0
    target_budget = max(1, safe_budget - ell_tokens)

    # Prefer keeping full lines / sentences before falling back to character binary search
    lines = working.split("\n")
    kept_lines: List[str] = []
    for ln in lines:
        cand = "\n".join(kept_lines + [ln]).strip()
        if estimate_tokens(cand, safety_margin=safety_margin) <= target_budget:
            kept_lines.append(ln)
        else:
            break

    if kept_lines:
        final_text = "\n".join(kept_lines).strip()
    else:
        parts = _SENTENCE_SPLIT_RE.split(working)
        kept_parts: List[str] = []
        for part in parts:
            cand = " ".join(kept_parts + [part]).strip()
            if estimate_tokens(cand, safety_margin=safety_margin) <= target_budget:
                kept_parts.append(part)
            else:
                break
        if kept_parts:
            final_text = " ".join(kept_parts).strip()
        else:
            final_text = _trim_single_chunk_to_tokens(working, target_budget, safety_margin=safety_margin)

    if ellipsis and final_text:
        with_ell = (final_text.rstrip() + ellipsis).strip()
        if estimate_tokens(with_ell, safety_margin=safety_margin) <= safe_budget:
            final_text = with_ell

    return {
        "text": final_text,
        "truncated": True,
        "original_chars": orig_chars,
        "final_chars": len(final_text),
        "original_tokens": orig_tokens,
        "final_tokens": estimate_tokens(final_text, safety_margin=safety_margin),
        "estimator": TOKEN_ESTIMATOR_VERSION,
    }


def truncate_prompt_to_tokens(
    prompt_text: str,
    max_tokens: int,
    *,
    preserve_reminder: bool = True,
    safety_margin: float = DEFAULT_SAFETY_MARGIN,
    hard_char_cap: Optional[int] = DEFAULT_DOS_CHAR_CEILING,
) -> Dict[str, Any]:
    """Heading-aware prompt truncation enforcing `max_tokens` with `# Style Reminder` preservation.

    Drops lower-priority optional sections first (matching `TRUNCATION_DROP_PRIORITY`),
    logs ONLY header names and counts (zero prompt body text), and guards against runaway
    payloads via a generous DoS `hard_char_cap` rather than tight legacy character caps.
    """
    normalized = str(prompt_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    orig_chars = len(normalized)
    orig_tokens = estimate_tokens(normalized, safety_margin=safety_margin)
    safe_budget = max(0, int(max_tokens))

    if not normalized:
        return {
            "text": "",
            "truncated": False,
            "original_chars": 0,
            "final_chars": 0,
            "original_tokens": 0,
            "final_tokens": 0,
            "dropped_sections": [],
            "reminder_reattached": False,
            "dos_capped": False,
            "estimator": TOKEN_ESTIMATOR_VERSION,
        }

    dos_capped = False
    if hard_char_cap is not None and hard_char_cap > 0 and len(normalized) > int(hard_char_cap):
        working = normalized[: int(hard_char_cap)].rstrip()
        dos_capped = True
    else:
        working = normalized

    if safe_budget > 0 and estimate_tokens(working, safety_margin=safety_margin) <= safe_budget:
        return {
            "text": working,
            "truncated": dos_capped,
            "original_chars": orig_chars,
            "final_chars": len(working),
            "original_tokens": orig_tokens,
            "final_tokens": estimate_tokens(working, safety_margin=safety_margin),
            "dropped_sections": [],
            "reminder_reattached": False,
            "dos_capped": dos_capped,
            "estimator": TOKEN_ESTIMATOR_VERSION,
        }

    sections = parse_h1_sections(working)
    if not sections:
        trimmed = truncate_text_to_tokens(
            working,
            safe_budget,
            safety_margin=safety_margin,
            hard_char_cap=hard_char_cap,
        )
        return {
            **trimmed,
            "dropped_sections": [],
            "reminder_reattached": False,
            "dos_capped": dos_capped,
        }

    dropped: List[Dict[str, Any]] = []
    reminder_section = ""
    if preserve_reminder:
        for hdr, body in sections:
            if hdr == "Style Reminder":
                reminder_section = body
                break

    def _join(items: List[Tuple[str, str]]) -> str:
        return "\n\n".join(b for _, b in items if b).strip()

    remaining = list(sections)
    for drop_hdr in TRUNCATION_DROP_PRIORITY:
        cur_text = _join(remaining)
        if estimate_tokens(cur_text, safety_margin=safety_margin) <= safe_budget:
            break
        for idx in range(len(remaining) - 1, -1, -1):
            if remaining[idx][0].lower() == drop_hdr.lower():
                removed_hdr, removed_body = remaining.pop(idx)
                dropped.append({"header": removed_hdr, "chars": len(removed_body)})
                break

    # Drop any other non-protected bottom sections (custom headers) before trimming anchors
    while estimate_tokens(_join(remaining), safety_margin=safety_margin) > safe_budget and len(remaining) > 1:
        victim_idx = -1
        for idx in range(len(remaining) - 1, -1, -1):
            hdr = remaining[idx][0]
            if hdr not in PROTECTED_ANCHOR_HEADERS and hdr != "Style Reminder":
                victim_idx = idx
                break
        if victim_idx == -1:
            break
        removed_hdr, removed_body = remaining.pop(victim_idx)
        dropped.append({"header": removed_hdr or "(preamble)", "chars": len(removed_body)})

    final_text = _join(remaining)
    reminder_reattached = False

    if estimate_tokens(final_text, safety_margin=safety_margin) > safe_budget:
        if preserve_reminder and reminder_section:
            rem_tok = estimate_tokens(reminder_section, safety_margin=safety_margin)
            if rem_tok + 32 < safe_budget:
                non_rem = "\n\n".join(b for h, b in remaining if h != "Style Reminder" and b).strip()
                trimmed_head = truncate_text_to_tokens(
                    non_rem,
                    max(1, safe_budget - rem_tok - 2),
                    safety_margin=safety_margin,
                    hard_char_cap=None,
                )["text"]
                final_text = f"{trimmed_head}\n\n{reminder_section}".strip() if trimmed_head else reminder_section
                reminder_reattached = True
            else:
                final_text = truncate_text_to_tokens(
                    final_text,
                    safe_budget,
                    safety_margin=safety_margin,
                    hard_char_cap=None,
                )["text"]
        else:
            final_text = truncate_text_to_tokens(
                final_text,
                safe_budget,
                safety_margin=safety_margin,
                hard_char_cap=None,
            )["text"]
    elif preserve_reminder and reminder_section and "Style Reminder" not in [h for h, _ in remaining]:
        cand = f"{final_text}\n\n{reminder_section}".strip() if final_text else reminder_section
        if estimate_tokens(cand, safety_margin=safety_margin) <= safe_budget:
            final_text = cand
            reminder_reattached = True

    return {
        "text": final_text,
        "truncated": True,
        "original_chars": orig_chars,
        "final_chars": len(final_text),
        "original_tokens": orig_tokens,
        "final_tokens": estimate_tokens(final_text, safety_margin=safety_margin),
        "dropped_sections": dropped,
        "reminder_reattached": reminder_reattached,
        "dos_capped": dos_capped,
        "estimator": TOKEN_ESTIMATOR_VERSION,
    }


__all__ = [
    "CACHE_MIN_TOKEN_THRESHOLDS",
    "DEFAULT_DOS_CHAR_CEILING",
    "DEFAULT_SAFETY_MARGIN",
    "TOKEN_ESTIMATOR_VERSION",
    "estimate_tokens",
    "estimate_tokens_detail",
    "evaluate_cache_thresholds",
    "truncate_prompt_to_tokens",
    "truncate_text_to_tokens",
]
