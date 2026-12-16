"""Method of Loci — Persona Prompt Template Linter, Section-Aware Truncation, and Relations Formatter.

Implements `docs/PERSONA_PROMPT_SPEC.md` (1a/1b):
- Character-count (not UTF-8 byte) budgeting:
  - Core prompt.md: 5000 recommended warning / 5500 hard cap / 1500 soft warning
  - App addon addons/<app>.md: 1500 recommended / 2000 hard cap
- Fixed English top-level headers in inverted-pyramid order:
  # Identity -> # Speech Style -> # Core Attitude -> # Internal Thinking
  -> # Optional Slots -> # Style Reference -> # Style Reminder
- Top anchor zone (# Identity + # Speech Style) <= 1500 chars check.
- Clean markdown lint (no **bold**, no numbered headings, no stray HTML tags outside code blocks).
- Preserved-zone diff lint (guarantees core speech anchors are never flattened during self-rewrite).
- Core/addon leakage & conflict lint + puppet.json custom mood/pose cross-check.
- Manifest change-reason quote-leak lint (prevents pasting prompt body sentences into reason metadata).
- Heading-level section truncation dropping bottom optional sections first, logging ONLY header names
  and character counts (0 bytes of prompt body text), and dynamically re-attaching `# Style Reminder`
  at the tail so RisuAI 8000-char / Council 6500-char caps never erase the bottom speech anchor.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

CORE_RECOMMENDED_CHARS = 5000
CORE_HARD_CAP_CHARS = 5500
CORE_SOFT_MIN_CHARS = 1500
ANCHOR_ZONE_MAX_CHARS = 1500
ADDON_RECOMMENDED_CHARS = 1500
ADDON_HARD_CAP_CHARS = 2000
RELATION_NOTE_MAX_CHARS = 40

REQUIRED_CORE_HEADERS: Tuple[str, ...] = (
    "Identity",
    "Speech Style",
    "Core Attitude",
    "Internal Thinking",
    "Style Reminder",
)
OPTIONAL_CORE_HEADERS: Tuple[str, ...] = (
    "Optional Slots",
    "Style Reference",
)
CANONICAL_HEADER_ORDER: Tuple[str, ...] = (
    "Identity",
    "Speech Style",
    "Core Attitude",
    "Internal Thinking",
    "Optional Slots",
    "Style Reference",
    "Style Reminder",
)
# Sections dropped first under truncation (bottom-most optional sections first)
TRUNCATION_DROP_PRIORITY: Tuple[str, ...] = (
    "Style Reference",
    "Optional Slots",
    "Internal Thinking",
    "Core Attitude",
)
PROTECTED_ANCHOR_HEADERS: frozenset[str] = frozenset({"Identity", "Speech Style"})

_H1_RE = re.compile(r"^#\s+(.+?)\s*$")
_NUMBERED_HEADING_RE = re.compile(r"^#{1,6}\s+\d+(?:\.\d+)*[\.\)\s]+")
_BOLD_MD_RE = re.compile(r"\*\*[^*\n]+\*\*")
_HTML_TAG_RE = re.compile(r"<(?:br|div|span|p|b|i|u|strong|em|hr|table|tr|td|th|details|summary)\b[^>]*>", re.IGNORECASE)
_APP_BOUND_CORE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("mcp_tool_reference", re.compile(r"\b(?:loci_wakeup|loci_recall|loci_get|loci_remember|loci_supersede|loci_reprioritize|loci_mood|palace\.db)\b")),
    ("antigravity_agents_reference", re.compile(r"\bAGENTS\.md\b|\[LOCI_PERSONA_OVERRIDE\]")),
    ("markdown_doc_rule_in_core", re.compile(r"\.md\s*파일.*토큰|마크다운\s*파일\s*작성\s*시")),
)
_MOOD_TOKEN_RE = re.compile(r"`([a-z][a-z0-9_]{1,32})`")
_STYLE_REFERENCE_DISCLAIMER_KEYWORDS = ("복제", "참고", "그대로", "예시")


def parse_h1_sections(text: str) -> List[Tuple[str, str]]:
    """Splits a markdown prompt into ordered `(header_name, full_section_text)` pairs.

    Any leading text before the first `# ` heading is emitted with `header_name == ""`.
    Respects fenced code blocks so `# comments` inside code blocks are never treated as headings.
    """
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    sections: List[Tuple[str, List[str]]] = []
    cur_header = ""
    cur_lines: List[str] = []
    in_fence = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            cur_lines.append(line)
            continue
        if not in_fence:
            m = _H1_RE.match(line)
            if m:
                if cur_lines or cur_header:
                    sections.append((cur_header, cur_lines))
                cur_header = m.group(1).strip()
                cur_lines = [line]
                continue
        cur_lines.append(line)

    if cur_lines or cur_header:
        sections.append((cur_header, cur_lines))

    return [(hdr, "\n".join(buf).strip()) for hdr, buf in sections if hdr or "\n".join(buf).strip()]


def _strip_code_fences(text: str) -> str:
    out: List[str] = []
    in_fence = False
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def lint_markdown_cleanliness(text: str) -> List[Dict[str, str]]:
    """Checks for token-wasting markdown decorations forbidden by spec (`**bold**`, numbered headings, HTML)."""
    issues: List[Dict[str, str]] = []
    plain = _strip_code_fences(text)
    if _BOLD_MD_RE.search(plain):
        issues.append({"code": "forbidden_bold_markdown", "severity": "error", "message": "Markdown bold (**...**) is forbidden in prompt/rule files."})
    for idx, line in enumerate(plain.split("\n"), start=1):
        if _NUMBERED_HEADING_RE.match(line.strip()):
            issues.append(
                {
                    "code": "numbered_heading",
                    "severity": "error",
                    "message": f"Numbered markdown heading at line {idx} is forbidden.",
                }
            )
            break
    if _HTML_TAG_RE.search(plain):
        issues.append({"code": "forbidden_html_tag", "severity": "error", "message": "Raw HTML formatting tags are forbidden in prompt/rule files."})
    return issues


def lint_core_prompt(
    prompt_text: str,
    *,
    addon_texts: Optional[Mapping[str, str]] = None,
    preserved_tokens: Optional[Sequence[str]] = None,
    puppet_json_path: Optional[Path | str] = None,
    canonical_moods: Optional[Sequence[str]] = None,
    strict_template: bool = True,
) -> Dict[str, Any]:
    """Validates a core `prompt.md` against the 1a `PERSONA_PROMPT_SPEC.md` specification."""
    normalized = str(prompt_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    char_count = len(normalized)
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []

    # 1. Character budget checks (strictly len(text), never UTF-8 bytes)
    if char_count > CORE_HARD_CAP_CHARS:
        errors.append(
            {
                "code": "core_over_hard_cap",
                "message": f"Core prompt length {char_count} exceeds hard cap {CORE_HARD_CAP_CHARS} chars.",
            }
        )
    elif char_count > CORE_RECOMMENDED_CHARS:
        warnings.append(
            {
                "code": "core_over_recommended",
                "message": f"Core prompt length {char_count} exceeds recommended {CORE_RECOMMENDED_CHARS} chars (hard cap {CORE_HARD_CAP_CHARS}).",
            }
        )
    if char_count < CORE_SOFT_MIN_CHARS:
        warnings.append(
            {
                "code": "core_below_soft_min",
                "message": f"Core prompt length {char_count} is below soft minimum {CORE_SOFT_MIN_CHARS} chars (check for accidental truncation/over-compression).",
            }
        )

    # 2. Markdown cleanliness
    for item in lint_markdown_cleanliness(normalized):
        if item["severity"] == "error":
            errors.append({"code": item["code"], "message": item["message"]})
        else:
            warnings.append({"code": item["code"], "message": item["message"]})

    # 3. Section header & inverted-pyramid order checks
    sections = parse_h1_sections(normalized)
    headers = [h for h, _ in sections if h]
    header_map = {h: body for h, body in sections if h}

    if strict_template:
        missing = [h for h in REQUIRED_CORE_HEADERS if h not in header_map]
        if missing:
            errors.append(
                {
                    "code": "missing_required_headers",
                    "message": f"Missing required template headers: {', '.join(missing)}",
                }
            )

        known_present = [h for h in headers if h in CANONICAL_HEADER_ORDER]
        expected_order = [h for h in CANONICAL_HEADER_ORDER if h in known_present]
        if known_present != expected_order:
            errors.append(
                {
                    "code": "header_order_violation",
                    "message": f"Headers out of inverted-pyramid order: got {known_present}, expected {expected_order}",
                }
            )

        # Anchor zone check (# Identity + # Speech Style within first 1500 chars)
        if "Identity" in header_map and "Speech Style" in header_map:
            anchor_end = normalized.find(header_map["Speech Style"]) + len(header_map["Speech Style"])
            if anchor_end > ANCHOR_ZONE_MAX_CHARS:
                errors.append(
                    {
                        "code": "anchor_zone_exceeded",
                        "message": f"Top anchor zone (# Identity + # Speech Style) ends at char {anchor_end}, exceeding {ANCHOR_ZONE_MAX_CHARS} chars.",
                    }
                )

        # Style Reference must include non-duplication disclaimer if present and non-empty
        if "Style Reference" in header_map:
            ref_body = header_map["Style Reference"]
            if len(ref_body.splitlines()) > 1 and not any(k in ref_body for k in _STYLE_REFERENCE_DISCLAIMER_KEYWORDS):
                warnings.append(
                    {
                        "code": "style_reference_missing_disclaimer",
                        "message": "# Style Reference should explicitly note that sketches are non-verbatim reference only.",
                    }
                )

        # Style Reminder should stay compact (1-2 lines of content)
        if "Style Reminder" in header_map:
            rem_lines = [ln.strip() for ln in header_map["Style Reminder"].splitlines()[1:] if ln.strip()]
            if not rem_lines:
                errors.append(
                    {
                        "code": "empty_style_reminder",
                        "message": "# Style Reminder must contain a 1-2 line bottom speech anchor.",
                    }
                )
            elif len(rem_lines) > 4:
                warnings.append(
                    {
                        "code": "verbose_style_reminder",
                        "message": f"# Style Reminder has {len(rem_lines)} lines; keep it to 1-2 compact lines.",
                    }
                )

    # 4. Preserved-zone diff check (anti-flattening)
    missing_preserved: List[str] = []
    for tok in preserved_tokens or ():
        clean = str(tok or "").strip()
        if clean and clean not in normalized:
            missing_preserved.append(clean)
    if missing_preserved:
        errors.append(
            {
                "code": "preserved_zone_missing",
                "message": f"Preserved speech/address tokens missing after rewrite: {', '.join(missing_preserved)}",
            }
        )

    # 5. App-bound rule leakage in core prompt
    for code, pat in _APP_BOUND_CORE_PATTERNS:
        if pat.search(normalized):
            warnings.append(
                {
                    "code": f"core_app_leak_{code}",
                    "message": f"App/tool-bound directive ({code}) detected in core prompt.md; move to addons/<app>.md.",
                }
            )

    # 6. Addon budgets, duplicate/conflict checks, and puppet.json mood cross-check
    addon_stats: Dict[str, int] = {}
    if addon_texts:
        core_lines = {ln.strip() for ln in normalized.splitlines() if len(ln.strip()) >= 18}
        for app_id, raw_addon in addon_texts.items():
            clean_addon = str(raw_addon or "").replace("\r\n", "\n").strip()
            addon_stats[str(app_id)] = len(clean_addon)
            if len(clean_addon) > ADDON_HARD_CAP_CHARS:
                errors.append(
                    {
                        "code": "addon_over_hard_cap",
                        "message": f"addons/{app_id}.md length {len(clean_addon)} exceeds hard cap {ADDON_HARD_CAP_CHARS} chars.",
                    }
                )
            elif len(clean_addon) > ADDON_RECOMMENDED_CHARS:
                warnings.append(
                    {
                        "code": "addon_over_recommended",
                        "message": f"addons/{app_id}.md length {len(clean_addon)} exceeds recommended {ADDON_RECOMMENDED_CHARS} chars.",
                    }
                )
            addon_lines = {ln.strip() for ln in clean_addon.splitlines() if len(ln.strip()) >= 18}
            overlap = core_lines & addon_lines
            if overlap:
                errors.append(
                    {
                        "code": "core_addon_duplicate",
                        "message": f"Duplicate directive lines found in both core prompt.md and addons/{app_id}.md ({len(overlap)} lines).",
                    }
                )

            if str(app_id) == "antigravity" and puppet_json_path:
                pp = Path(puppet_json_path)
                if pp.is_file():
                    try:
                        pdata = json.loads(pp.read_text(encoding="utf-8"))
                        valid_moods = set(canonical_moods or ())
                        if isinstance(pdata.get("expressions"), dict):
                            valid_moods.update(str(k) for k in pdata["expressions"].keys())
                        elif isinstance(pdata.get("expressions"), list):
                            for item in pdata["expressions"]:
                                if isinstance(item, dict) and item.get("id"):
                                    valid_moods.add(str(item["id"]))
                        if isinstance(pdata.get("poses"), dict):
                            valid_moods.update(str(k) for k in pdata["poses"].keys())
                        elif isinstance(pdata.get("poses"), list):
                            for item in pdata["poses"]:
                                if isinstance(item, dict) and item.get("id"):
                                    valid_moods.add(str(item["id"]))
                        # Check mood tokens specifically on lines mentioning loci_mood or 표정
                        for line in clean_addon.splitlines():
                            if "loci_mood" in line or "표정" in line:
                                for tok in _MOOD_TOKEN_RE.findall(line):
                                    if tok in ("loci_mood", "scope", "shared", "auto", "default"):
                                        continue
                                    if valid_moods and tok not in valid_moods:
                                        warnings.append(
                                            {
                                                "code": "puppet_mood_mismatch",
                                                "message": f"addons/antigravity.md references unknown mood/pose token '{tok}' not declared in puppet.json.",
                                            }
                                        )
                    except Exception:
                        pass

    return {
        "ok": len(errors) == 0,
        "char_count": char_count,
        "headers": headers,
        "addon_chars": addon_stats,
        "errors": errors,
        "warnings": warnings,
    }


def lint_manifest_reason(reason: str, prompt_text: str, *, min_match_chars: int = 24) -> Dict[str, Any]:
    """Ensures manifest change-reason text summarizes the change without quoting raw prompt body sentences."""
    clean_reason = re.sub(r"\s+", " ", str(reason or "").strip())
    clean_prompt = re.sub(r"\s+", " ", str(prompt_text or "").strip())
    if not clean_reason:
        return {"ok": False, "code": "empty_reason", "message": "Version change reason is required."}
    if len(clean_reason) > 240:
        return {"ok": False, "code": "reason_too_long", "message": "Version change reason must be <= 240 chars."}
    if clean_prompt and len(clean_reason) >= min_match_chars:
        # Sliding window substring check against prompt body (ignoring header markers)
        step = 6
        for start in range(0, len(clean_reason) - min_match_chars + 1, step):
            window = clean_reason[start : start + min_match_chars]
            if window in clean_prompt:
                return {
                    "ok": False,
                    "code": "reason_quotes_prompt_body",
                    "message": "Manifest change reason must not quote raw prompt body text; write a short summary instead.",
                }
    return {"ok": True, "code": "", "message": ""}


def normalize_relations_map(raw: Any) -> Dict[str, Dict[str, str]]:
    """Normalizes `meta.json -> relations` (objective address + <= 40 char keyword per peer)."""
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[str, Dict[str, str]] = {}
    for target_id, entry in raw.items():
        tid = str(target_id or "").strip().lower()
        if not tid:
            continue
        if isinstance(entry, Mapping):
            addr = str(entry.get("address_as") or entry.get("address") or "").strip()[:32]
            note = str(entry.get("relation_note") or entry.get("note") or "").strip()[:RELATION_NOTE_MAX_CHARS]
        elif isinstance(entry, str):
            addr = entry.strip()[:32]
            note = ""
        else:
            continue
        if addr or note:
            out[tid] = {"address_as": addr, "relation_note": note}
    return out


def format_attendee_relations_block(
    participant: Mapping[str, Any],
    attendees: Sequence[Mapping[str, Any]],
) -> str:
    """Formats ONLY the attending peers' objective relations from `meta.json -> relations`."""
    self_id = str(participant.get("id") or "").strip().lower()
    rels = normalize_relations_map(participant.get("relations"))
    if not rels:
        return ""
    lines: List[str] = []
    for peer in attendees:
        pid = str(peer.get("id") or "").strip().lower()
        if not pid or pid == self_id:
            continue
        entry = rels.get(pid)
        if not entry:
            continue
        pname = str(peer.get("display_name") or pid).strip()
        addr = entry.get("address_as") or pname
        note = entry.get("relation_note") or ""
        if note:
            lines.append(f"- {pname}({pid}): 호칭='{addr}' | 관계={note}")
        else:
            lines.append(f"- {pname}({pid}): 호칭='{addr}'")
    if not lines:
        return ""
    return "## 참석자 상호 호칭표\n" + "\n".join(lines)


def truncate_prompt_by_sections(
    prompt_text: str,
    max_chars: int,
    *,
    preserve_reminder: bool = True,
    on_drop: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Heading-aware truncation dropping bottom optional sections first and keeping `# Style Reminder` alive.

    Never emits prompt body text in drop metadata — ONLY section header names and character counts.
    """
    raw = str(prompt_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    limit = max(200, int(max_chars))
    if len(raw) <= limit:
        return {
            "text": raw,
            "truncated": False,
            "dropped_sections": [],
            "reminder_reattached": False,
            "original_chars": len(raw),
            "final_chars": len(raw),
        }

    sections = parse_h1_sections(raw)
    if len(sections) <= 1 and (not sections or not sections[0][0]):
        # Unstructured legacy prompt without H1 headings: fall back cleanly
        trimmed = raw[: max(1, limit - 15)].rstrip() + "\n...(truncated)"
        drop_info = [{"header": "(unstructured_tail)", "chars": len(raw) - len(trimmed)}]
        if on_drop is not None:
            on_drop({"dropped_sections": drop_info, "original_chars": len(raw), "final_chars": len(trimmed)})
        return {
            "text": trimmed,
            "truncated": True,
            "dropped_sections": drop_info,
            "reminder_reattached": False,
            "original_chars": len(raw),
            "final_chars": len(trimmed),
        }

    reminder_block = ""
    working: List[Tuple[str, str]] = []
    for hdr, body in sections:
        if preserve_reminder and hdr.lower() == "style reminder":
            reminder_block = body
        else:
            working.append((hdr, body))

    def _assemble(items: List[Tuple[str, str]], rem: str) -> str:
        parts = [b for _h, b in items if b]
        if rem:
            parts.append(rem)
        return "\n\n".join(parts).strip()

    dropped: List[Dict[str, Any]] = []
    assembled = _assemble(working, reminder_block)

    # 1. Drop explicitly prioritized optional/lower sections first
    if len(assembled) > limit:
        for drop_hdr in TRUNCATION_DROP_PRIORITY:
            if len(assembled) <= limit:
                break
            for idx in range(len(working) - 1, -1, -1):
                if working[idx][0].lower() == drop_hdr.lower():
                    removed_hdr, removed_body = working.pop(idx)
                    dropped.append({"header": removed_hdr, "chars": len(removed_body)})
                    assembled = _assemble(working, reminder_block)
                    break

    # 2. Drop any other non-protected bottom sections (custom headers) from bottom up
    while len(assembled) > limit and len(working) > 1:
        victim_idx = -1
        for idx in range(len(working) - 1, -1, -1):
            if working[idx][0] not in PROTECTED_ANCHOR_HEADERS:
                victim_idx = idx
                break
        if victim_idx == -1:
            break
        removed_hdr, removed_body = working.pop(victim_idx)
        dropped.append({"header": removed_hdr or "(preamble)", "chars": len(removed_body)})
        assembled = _assemble(working, reminder_block)

    # 3. Last resort: if even protected anchors + reminder exceed limit, trim body while keeping reminder tail
    if len(assembled) > limit:
        if reminder_block and len(reminder_block) + 32 < limit:
            head_budget = limit - len(reminder_block) - 18
            head_text = _assemble(working, "")[: max(1, head_budget)].rstrip()
            dropped.append({"header": "(anchor_tail_trim)", "chars": max(0, len(assembled) - limit)})
            assembled = f"{head_text}\n...(truncated)\n\n{reminder_block}".strip()
        else:
            dropped.append({"header": "(hard_limit_trim)", "chars": max(0, len(assembled) - limit)})
            assembled = assembled[: max(1, limit - 15)].rstrip() + "\n...(truncated)"

    reminder_reattached = bool(reminder_block and reminder_block in assembled)
    if dropped and on_drop is not None:
        on_drop(
            {
                "dropped_sections": list(dropped),
                "original_chars": len(raw),
                "final_chars": len(assembled),
                "reminder_reattached": reminder_reattached,
            }
        )

    return {
        "text": assembled,
        "truncated": True,
        "dropped_sections": dropped,
        "reminder_reattached": reminder_reattached,
        "original_chars": len(raw),
        "final_chars": len(assembled),
    }


__all__ = [
    "ADDON_HARD_CAP_CHARS",
    "ADDON_RECOMMENDED_CHARS",
    "ANCHOR_ZONE_MAX_CHARS",
    "CANONICAL_HEADER_ORDER",
    "CORE_HARD_CAP_CHARS",
    "CORE_RECOMMENDED_CHARS",
    "CORE_SOFT_MIN_CHARS",
    "OPTIONAL_CORE_HEADERS",
    "PROTECTED_ANCHOR_HEADERS",
    "RELATION_NOTE_MAX_CHARS",
    "REQUIRED_CORE_HEADERS",
    "TRUNCATION_DROP_PRIORITY",
    "format_attendee_relations_block",
    "lint_core_prompt",
    "lint_manifest_reason",
    "lint_markdown_cleanliness",
    "normalize_relations_map",
    "parse_h1_sections",
    "truncate_prompt_by_sections",
]
