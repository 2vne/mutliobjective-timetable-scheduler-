"""AI-powered natural-language timetable constraint parser and feasibility evaluator.

Supports:
1. Multi-provider LLM parsing (Google Gemini via `google.genai`, Anthropic Claude via `anthropic`,
   and OpenAI via `openai`) grounded in the institution's live faculty, courses, divisions, rooms,
   and time-slot grid.
2. Deterministic smart NLP fallback parser when no API key is configured, so multi-constraint
   natural-language input always parses into structured `DynamicConstraintRule` objects offline.
3. Fast candidate + CP-SAT feasibility pre-check before committing constraints to a full solve.
"""
from __future__ import annotations

import base64
import copy
import csv
import html
import io
import json
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from engine.dynamic_constraints import (
    DAY_NAMES,
    _parse_hhmm_minutes,
    normalize_dynamic_rule,
)
from engine.models import ProblemInstance, expand_requirements
from engine.solvers.candidates import build_candidates


_ENV_CACHE: dict[str, str] | None = None


def _load_dotenv_file() -> dict[str, str]:
    global _ENV_CACHE
    if _ENV_CACHE is not None:
        return _ENV_CACHE
    vals: dict[str, str] = {}
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            pass
    _ENV_CACHE = vals
    return vals


def _get_api_key(env_name: str, override_key: str | None = None) -> str:
    if override_key and override_key.strip():
        return override_key.strip()
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    return _load_dotenv_file().get(env_name, "").strip()


def get_ai_provider_status() -> dict[str, Any]:
    """Report which AI LLM providers are configured via environment / .env."""
    configured: list[dict[str, str]] = []
    gemini_key = _get_api_key("GEMINI_API_KEY") or _get_api_key("GOOGLE_API_KEY")
    anthropic_key = _get_api_key("ANTHROPIC_API_KEY")
    openai_key = _get_api_key("OPENAI_API_KEY")

    if gemini_key:
        configured.append({"provider": "gemini", "model": "gemini-2.5-flash"})
    if anthropic_key:
        configured.append({"provider": "anthropic", "model": "claude-sonnet-4-20250514"})
    if openai_key:
        configured.append({"provider": "openai", "model": "gpt-4o-mini"})

    if configured:
        primary = configured[0]
        return {
            "available": True,
            "provider": primary["provider"],
            "model": primary["model"],
            "configured_providers": configured,
        }
    return {
        "available": False,
        "provider": "local_nlp",
        "model": "Smart Rule Parser (Offline NLP)",
        "configured_providers": [],
    }


def _build_institution_context(problem: ProblemInstance | None) -> str:
    if problem is None:
        return "No active problem snapshot loaded. Use standard university codes."

    fac_lines = [f"  - {f.id}: {f.name}" for f in problem.faculty[:60]]
    course_lines = [f"  - {c.code}: {c.title} (theory={c.theory_sessions_per_week}, lab={c.practical_sessions_per_week})"
                    for c in problem.courses[:80]]
    div_lines = [f"  - {d.id} (sem={d.semester}, students={d.student_count})" for d in problem.divisions[:30]]
    room_lines = [f"  - {r.id}: {r.name} ({r.room_type}, cap={r.capacity})" for r in problem.rooms[:40]]

    # Summarize day/period grid
    periods: dict[int, tuple[str, str]] = {}
    for ts in problem.time_slots:
        if ts.period not in periods:
            periods[ts.period] = (ts.start, ts.end)
    period_lines = [f"  - period {p}: {st} - {en}" for p, (st, en) in sorted(periods.items())]

    return (
        "INSTITUTION ENTITIES:\n"
        f"Days: 0=Monday, 1=Tuesday, 2=Wednesday, 3=Thursday, 4=Friday\n"
        "Periods:\n" + "\n".join(period_lines) + "\n"
        "Faculty (id: name):\n" + ("\n".join(fac_lines) or "  (none)") + "\n"
        "Courses (code: title):\n" + ("\n".join(course_lines) or "  (none)") + "\n"
        "Divisions:\n" + ("\n".join(div_lines) or "  (none)") + "\n"
        "Rooms:\n" + ("\n".join(room_lines) or "  (none)")
    )


_LLM_SYSTEM_PROMPT = """You are an expert university timetable constraint compiler.
Convert the user's natural-language constraint text (which may contain 1, 2, 3, or many separate constraints) into a JSON object with this exact shape:
{
  "constraints": [
    {
      "raw_text": "exact snippet from user input",
      "summary": "clear 1-sentence human summary of the rule",
      "rule_type": "<one of the 8 allowed types below>",
      "hardness": "hard" | "soft",
      "weight": 250,
      "faculty_id": "exact faculty id or null or 'ALL'",
      "course_code": "exact course code or null",
      "course_codes": ["list of course codes for pairing rules, else []"],
      "division_id": "exact division id, or year tag 'SY'/'TY'/'BTECH', or null",
      "room_id": "exact room id or null",
      "session_type": "all" | "Theory" | "Practical" | "Tutorial",
      "mode": "<see allowed modes per rule_type>",
      "days": [0..4],
      "periods": [0..9],
      "start_time": "HH:MM or ''",
      "end_time": "HH:MM or ''",
      "metric": "max_daily_hours" | "max_consecutive" | "min_free_days" | null,
      "value": integer or null,
      "day": integer 0..4 or null,
      "period": integer or null
    }
  ],
  "warnings": ["any ambiguities or unresolved names"]
}

Allowed rule_type values and their modes:
1. "faculty_time_rule": mode = "forbid" (cannot teach in days/time) or "require_only" (can ONLY teach in days/time). Use faculty_id.
2. "faculty_load_rule": metric = "max_daily_hours" | "max_consecutive" | "min_free_days", value = int. Use faculty_id (or "ALL").
3. "course_time_rule": mode = "forbid" or "require_only". Use course_code, optional division_id, optional session_type, days/periods/start_time/end_time.
4. "division_time_rule": mode = "forbid" or "require_only". Use division_id (can be 'SY', 'TY', 'BTECH', or division id), optional session_type, days/periods/start_time/end_time.
5. "room_rule": mode = "forbid_room_slots" (room unavailable on days/times) | "require_room" (course/division must use room_id) | "forbid_room_for_target" (course/division/faculty cannot use room_id).
6. "course_pairing_rule": mode = "concurrent" (same slot) | "no_overlap" (disjoint slots) | "different_days". Use course_codes list (len>=2).
7. "course_daily_rule": mode = "no_consecutive" (no back-to-back lectures) | "max_per_day" (value=int). Use course_code and/or division_id.
8. "pin_session_rule": pin a session of course_code (+ optional division_id, session_type, room_id) to a specific day (0..4) and period or start_time ("HH:MM").

Rules:
- Always split multiple constraints (numbered, bulleted, newline-separated, or joined clauses) into separate entries in "constraints".
- Use 24-hour "HH:MM" for start_time/end_time (e.g. "before 12 PM" -> start_time="00:00", end_time="12:00"; "after 2 PM" -> start_time="14:00", end_time="23:59").
- Match entities to exact IDs from INSTITUTION ENTITIES whenever possible.
- Set hardness="soft" for preference words ("prefer", "try", "ideally", "avoid if possible"); hardness="hard" for strict words ("must", "no", "never", "cannot", "only", "strictly", "unavailable").
- Return valid JSON only, no markdown fences."""


def _extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            return json.loads(m.group(0))
        raise


def _ground_rule_to_problem(rule: dict[str, Any], problem: ProblemInstance | None) -> dict[str, Any]:
    """Snap fuzzy entity names returned by LLM/NLP onto exact ProblemInstance IDs."""
    if problem is None:
        return rule

    # Ground faculty_id
    fid = rule.get("faculty_id")
    if fid and fid.upper() != "ALL":
        f_upper = fid.strip().upper()
        exact = next((f.id for f in problem.faculty if f.id.upper() == f_upper), None)
        if not exact:
            by_name = next(
                (f.id for f in problem.faculty if f_upper in f.name.upper() or f.name.upper() in f_upper),
                None,
            )
            if by_name:
                rule["faculty_id"] = by_name
        else:
            rule["faculty_id"] = exact

    # Ground course_code & course_codes
    def _snap_course(code: str | None) -> str | None:
        if not code:
            return None
        cu = code.strip().upper()
        for c in problem.courses:
            if c.code.upper() == cu or c.code.rsplit("::", 1)[-1].upper() == cu:
                return c.code.rsplit("::", 1)[-1] if "::" in c.code else c.code
        for c in problem.courses:
            if cu in c.title.upper():
                return c.code.rsplit("::", 1)[-1] if "::" in c.code else c.code
        return code

    if rule.get("course_code"):
        rule["course_code"] = _snap_course(rule["course_code"])
    if rule.get("course_codes"):
        rule["course_codes"] = [_snap_course(c) or c for c in rule["course_codes"]]

    # Ground room_id
    rid = rule.get("room_id")
    if rid:
        ru = rid.strip().upper()
        exact_r = next((r.id for r in problem.rooms if r.id.upper() == ru or r.name.upper() == ru), None)
        if not exact_r:
            exact_r = next((r.id for r in problem.rooms if ru in r.name.upper() or ru in r.id.upper()), None)
        if exact_r:
            rule["room_id"] = exact_r

    return rule


def _call_gemini(prompt: str, api_key: str) -> tuple[dict[str, Any], str]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    model_name = "gemini-2.5-flash"
    resp = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=_LLM_SYSTEM_PROMPT,
            temperature=0.1,
            response_mime_type="application/json",
        ),
    )
    return _extract_json_payload(resp.text or "{}"), model_name


def _call_anthropic(prompt: str, api_key: str) -> tuple[dict[str, Any], str]:
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    model_name = "claude-sonnet-4-20250514"
    msg = client.messages.create(
        model=model_name,
        max_tokens=2048,
        system=_LLM_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text")
    return _extract_json_payload(text), model_name


def _call_openai(prompt: str, api_key: str) -> tuple[dict[str, Any], str]:
    import openai

    client = openai.OpenAI(api_key=api_key)
    model_name = "gpt-4o-mini"
    resp = client.chat.completions.create(
        model=model_name,
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _LLM_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    )
    content = resp.choices[0].message.content or "{}"
    return _extract_json_payload(content), model_name


# ---------------------------------------------------------------------------
# Deterministic Smart NLP Fallback Parser (works without external API keys)
# ---------------------------------------------------------------------------
_DAY_TOKENS = [
    (r"\bmon(?:day)?s?\b", 0),
    (r"\btue(?:sday)?s?\b", 1),
    (r"\bwed(?:nesday)?s?\b", 2),
    (r"\bthu(?:rsday)?s?\b", 3),
    (r"\bfri(?:day)?s?\b", 4),
    (r"\bsat(?:urday)?s?\b", 5),
]


def _split_constraint_clauses(text: str) -> list[str]:
    """Split multi-line, numbered, bulleted, or semicolon-delimited text into constraint strings."""
    lines: list[str] = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        s = raw_line.strip()
        if not s:
            continue
        # Split on semicolons
        for part in re.split(r";+", s):
            p = part.strip()
            if not p:
                continue
            # Strip leading list markers like "1.", "2)", "-", "*", "•"
            p = re.sub(r"^(?:\d+[\.\)]\s*|[-*•]\s+)", "", p).strip()
            if p:
                lines.append(p)

    # If user typed a single paragraph with multiple sentences separated by ". "
    if len(lines) == 1 and ". " in lines[0]:
        # Avoid splitting "Dr. " or "Prof. "
        protected = re.sub(r"\b(Dr|Prof|Mr|Ms|Mrs)\.\s+", r"\1<DOT> ", lines[0], flags=re.IGNORECASE)
        sents = [s.replace("<DOT>", ".").strip(" .") for s in re.split(r"\.\s+", protected) if s.strip()]
        if len(sents) > 1:
            return sents

    return lines


def _extract_days(clause: str) -> list[int]:
    low = clause.lower()
    # Range: mon-thu, monday to thursday
    range_m = re.search(
        r"\b(mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?)\s*(?:-|to|through)\s*(mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?)\b",
        low,
    )
    if range_m:
        day_lookup = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4}
        d1 = day_lookup[range_m.group(1)[:3]]
        d2 = day_lookup[range_m.group(2)[:3]]
        if d1 <= d2:
            return list(range(d1, d2 + 1))

    if re.search(r"\b(?:all\s+(?:week|days)|weekdays?|every\s*day)\b", low):
        return [0, 1, 2, 3, 4]

    days: list[int] = []
    for pattern, idx in _DAY_TOKENS:
        if re.search(pattern, low) and idx not in days:
            days.append(idx)
    return sorted(days)


def _extract_time_window(clause: str, problem: ProblemInstance | None) -> tuple[list[int], str, str]:
    """Return (periods, start_time, end_time)."""
    low = clause.lower()
    periods: list[int] = []
    start_time = ""
    end_time = ""

    # Explicit periods: "period 0", "periods 1 to 3", "first period", "last period"
    p_range = re.search(r"\bperiods?\s*(\d+)\s*(?:-|to)\s*(\d+)\b", low)
    if p_range:
        p1, p2 = int(p_range.group(1)), int(p_range.group(2))
        periods = list(range(min(p1, p2), max(p1, p2) + 1))
    else:
        for pm in re.finditer(r"\bperiod\s*(\d+)\b", low):
            p = int(pm.group(1))
            if p not in periods:
                periods.append(p)

    if "first period" in low and 0 not in periods:
        periods.append(0)
    if "last period" in low:
        max_p = max((t.period for t in problem.time_slots), default=9) if problem else 9
        if max_p not in periods:
            periods.append(max_p)

    # Time range: "between 10:00 and 14:00", "from 10 am to 2 pm", "10:00 - 13:00"
    time_pat = r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)"
    tr = re.search(rf"(?:between|from)?\s*{time_pat}\s*(?:and|to|-)\s*{time_pat}", low)
    if tr and (("am" in tr.group(0) or "pm" in tr.group(0) or ":" in tr.group(0)) or "between" in tr.group(0) or "from" in tr.group(0)):
        m1 = _parse_hhmm_minutes(tr.group(1))
        m2 = _parse_hhmm_minutes(tr.group(2))
        # Heuristic: if user wrote "2 to 5 pm", first number < 8 without am/pm is PM
        if m1 is not None and m2 is not None:
            if m1 < 8 * 60 and "am" not in tr.group(1) and "pm" not in tr.group(1) and m2 >= 12 * 60:
                m1 += 12 * 60
            start_time = f"{m1 // 60:02d}:{m1 % 60:02d}"
            end_time = f"{m2 // 60:02d}:{m2 % 60:02d}"
            return sorted(periods), start_time, end_time

    # "before 11 am" / "until 12:00"
    bf = re.search(rf"\b(?:before|until|till|prior\s+to)\s*{time_pat}", low)
    if bf:
        m = _parse_hhmm_minutes(bf.group(1))
        if m is not None:
            if m < 7 * 60 and "am" not in bf.group(1):
                m += 12 * 60
            return sorted(periods), "00:00", f"{m // 60:02d}:{m % 60:02d}"

    # "after 2 pm" / "from 14:00"
    af = re.search(rf"\b(?:after|from|post|starting)\s*{time_pat}", low)
    if af:
        m = _parse_hhmm_minutes(af.group(1))
        if m is not None:
            if m < 7 * 60 and "am" not in af.group(1):
                m += 12 * 60
            return sorted(periods), f"{m // 60:02d}:{m % 60:02d}", "23:59"

    # "at 8 am" / "at 10:00"
    at_m = re.search(rf"\bat\s+{time_pat}", low)
    if at_m:
        m = _parse_hhmm_minutes(at_m.group(1))
        if m is not None:
            if m < 7 * 60 and "am" not in at_m.group(1):
                m += 12 * 60
            return sorted(periods), f"{m // 60:02d}:{m % 60:02d}", f"{(m + 60) // 60:02d}:{(m + 60) % 60:02d}"

    # Named time of day
    if not periods:
        if "morning" in low:
            start_time, end_time = "08:00", "12:00"
        elif "afternoon" in low:
            start_time, end_time = "12:00", "17:00"
        elif "evening" in low:
            start_time, end_time = "16:00", "20:00"

    return sorted(periods), start_time, end_time


def _match_faculty_in_clause(clause: str, problem: ProblemInstance | None) -> str | None:
    if problem is None:
        m = re.search(r"\b(?:prof\.?|dr\.?|faculty)\s+([A-Za-z]{2,15})\b", clause, re.IGNORECASE)
        return m.group(1).upper() if m else None

    # 1. Exact faculty ID word match (case-sensitive priority first for short codes like "AS", "MD")
    for f in problem.faculty:
        if re.search(rf"\b{re.escape(f.id)}\b", clause):
            return f.id
    # 2. Explicit "Prof/Dr <CODE>" case-insensitive
    for f in problem.faculty:
        if re.search(rf"\b(?:prof\.?|dr\.?|mr\.?|ms\.?|mrs\.?|faculty)\s+{re.escape(f.id)}\b", clause, re.IGNORECASE):
            return f.id
    # 3. Faculty name / surname match
    low = clause.lower()
    for f in problem.faculty:
        clean_name = re.sub(r"^(?:dr\.?|prof\.?|mr\.?|ms\.?|mrs\.?)\s*", "", f.name, flags=re.IGNORECASE).strip()
        if clean_name and clean_name.lower() in low:
            return f.id
        parts = [p for p in re.split(r"\s+", clean_name) if len(p) >= 4]
        if any(re.search(rf"\b{re.escape(p.lower())}\b", low) for p in parts):
            return f.id
    # 4. Case-insensitive fallback for codes >= 2 chars
    for f in problem.faculty:
        if len(f.id) >= 2 and re.search(rf"\b{re.escape(f.id)}\b", clause, re.IGNORECASE):
            if f.id.upper() not in {"AM", "PM", "NO", "IN", "ON", "AT", "TO", "OR", "BY", "AS", "IS"}:
                return f.id
    return None


def _match_courses_in_clause(clause: str, problem: ProblemInstance | None) -> list[str]:
    if problem is None:
        return []
    found: list[str] = []
    seen_unqual: set[str] = set()
    low = clause.lower()
    for c in problem.courses:
        unqual = c.code.rsplit("::", 1)[-1]
        if unqual.upper() in seen_unqual:
            continue
        if re.search(rf"\b{re.escape(unqual)}\b", clause, re.IGNORECASE):
            found.append(unqual)
            seen_unqual.add(unqual.upper())
            continue
        if len(c.title) >= 4 and c.title.lower() in low:
            found.append(unqual)
            seen_unqual.add(unqual.upper())
    return found


def _match_division_in_clause(clause: str, problem: ProblemInstance | None) -> str | None:
    low = clause.lower()
    year_tag = None
    if re.search(r"\b(?:sy|second\s+year|sem(?:ester)?\s*[34])\b", low):
        year_tag = "SY"
    elif re.search(r"\b(?:ty|third\s+year|sem(?:ester)?\s*[56])\b", low):
        year_tag = "TY"
    elif re.search(r"\b(?:b\.?\s*tech|final\s+year|fourth\s+year|sem(?:ester)?\s*[78])\b", low):
        year_tag = "BTECH"

    div_name = None
    if problem is not None:
        for d in problem.divisions:
            unqual = d.id.rsplit("::", 1)[-1]
            if re.search(rf"\b{re.escape(d.id)}\b", clause, re.IGNORECASE):
                return d.id
            if re.search(rf"\b(?:div(?:ision)?\s+)?{re.escape(unqual)}\b", clause, re.IGNORECASE):
                div_name = unqual
                break
    else:
        dm = re.search(r"\b(D[1-4])\b", clause, re.IGNORECASE)
        if dm:
            div_name = dm.group(1).upper()

    if year_tag and div_name:
        return f"{year_tag} {div_name}"
    return year_tag or div_name


def _match_room_in_clause(clause: str, problem: ProblemInstance | None) -> str | None:
    if problem is None:
        rm = re.search(r"\b(?:CR\d+|L\d+)\b", clause, re.IGNORECASE)
        return rm.group(0).upper() if rm else None
    low = clause.lower()
    for r in problem.rooms:
        if re.search(rf"\b{re.escape(r.id)}\b", clause, re.IGNORECASE):
            return r.id
        if len(r.name) >= 3 and r.name.lower() in low:
            return r.id
        # Handle "Lab 2" -> "L2"
        m_lab = re.search(r"\blab\s*[-#]?\s*(\d+)\b", low)
        if m_lab and r.id.upper() == f"L{m_lab.group(1)}":
            return r.id
    return None


def _detect_session_type(clause: str) -> str:
    low = clause.lower()
    if re.search(r"\b(?:labs?|practicals?)\b", low):
        return "Practical"
    if re.search(r"\btutorials?\b", low):
        return "Tutorial"
    if re.search(r"\b(?:theory|lectures?)\b", low):
        return "Theory"
    return "all"


def _parse_constraints_local(
    text: str,
    problem: ProblemInstance | None,
    default_hardness: str = "auto",
) -> tuple[list[dict[str, Any]], list[str]]:
    clauses = _split_constraint_clauses(text)
    rules: list[dict[str, Any]] = []
    warnings: list[str] = []

    for idx, clause in enumerate(clauses):
        low = clause.lower()
        hardness = default_hardness
        if hardness not in ("hard", "soft"):
            if re.search(r"\b(?:prefer|ideally|try\s+to|if\s+possible|soft|minimize|avoid\s+if)\b", low):
                hardness = "soft"
            else:
                hardness = "hard"

        days = _extract_days(clause)
        periods, start_time, end_time = _extract_time_window(clause, problem)
        faculty_id = _match_faculty_in_clause(clause, problem)
        courses = _match_courses_in_clause(clause, problem)
        division_id = _match_division_in_clause(clause, problem)
        room_id = _match_room_in_clause(clause, problem)
        session_type = _detect_session_type(clause)

        is_only = bool(re.search(r"\b(?:only|must\s+be\s+(?:in|on|before|after|between)|exclusively|restricted\s+to)\b", low))
        is_forbid = bool(re.search(r"\b(?:no|not|never|cannot|can't|unavailable|free|off|ban|forbid|maintenance|avoid|don't|do\s+not)\b", low))
        mode = "require_only" if (is_only and not is_forbid) else "forbid"
        if "before" in low and not is_forbid and (start_time or end_time):
            mode = "require_only"
        if "after" in low and is_only and not is_forbid:
            mode = "require_only"

        rule: dict[str, Any] | None = None

        # 1. Course pairing (2+ courses)
        if len(courses) >= 2 and re.search(r"\b(?:same\s+time|concurrent|together|parallel|overlap|clash|different\s+days?)\b", low):
            if re.search(r"\bdifferent\s+days?\b", low):
                p_mode = "different_days"
            elif re.search(r"\b(?:not\s+overlap|no\s+overlap|never\s+overlap|disjoint|separate)\b", low):
                p_mode = "no_overlap"
            else:
                p_mode = "concurrent"
            rule = {
                "raw_text": clause,
                "summary": f"{'Synchronize' if p_mode == 'concurrent' else 'Separate'} courses {', '.join(courses)} ({p_mode.replace('_', ' ')})",
                "rule_type": "course_pairing_rule",
                "course_codes": courses,
                "division_id": division_id,
                "session_type": session_type,
                "mode": p_mode,
                "hardness": hardness,
            }

        # 2. Pin session
        elif courses and re.search(r"\b(?:pin|fix|schedule\s+.*\s+on|must\s+be\s+scheduled\s+on)\b", low) and len(days) == 1 and (periods or start_time):
            rule = {
                "raw_text": clause,
                "summary": f"Pin {courses[0]} on {DAY_NAMES[days[0]]} at {start_time or f'period {periods[0]}'}",
                "rule_type": "pin_session_rule",
                "course_code": courses[0],
                "division_id": division_id,
                "session_type": session_type,
                "day": days[0],
                "period": periods[0] if periods else None,
                "start_time": start_time,
                "room_id": room_id,
                "hardness": hardness,
            }

        # 3. Faculty load limit
        elif (faculty_id or re.search(r"\bfaculty|teachers?\b", low)) and re.search(
            r"\b(?:max(?:imum)?|at\s+most|no\s+more\s+than)\s*(\d+)\s*(?:hours?|hrs?|lectures?|classes|consecutive)|(\d+)\s+free\s+days?\b",
            low,
        ):
            m_con = re.search(r"(?:max(?:imum)?|at\s+most|no\s+more\s+than)\s*(\d+)\s*consecutive", low)
            m_free = re.search(r"(\d+)\s+free\s+days?", low)
            m_hrs = re.search(r"(?:max(?:imum)?|at\s+most|no\s+more\s+than)\s*(\d+)\s*(?:hours?|hrs?|lectures?|classes)", low)
            if m_con:
                metric, val = "max_consecutive", int(m_con.group(1))
            elif m_free:
                metric, val = "min_free_days", int(m_free.group(1))
            else:
                metric, val = "max_daily_hours", int(m_hrs.group(1)) if m_hrs else 4
            fid = faculty_id or "ALL"
            rule = {
                "raw_text": clause,
                "summary": f"Faculty {fid}: {metric.replace('_', ' ')} = {val}",
                "rule_type": "faculty_load_rule",
                "faculty_id": fid,
                "metric": metric,
                "value": val,
                "days": days,
                "hardness": hardness,
            }

        # 4. Course daily limit / no consecutive
        elif (courses or re.search(r"\bsame\s+subject|same\s+course\b", low)) and re.search(
            r"\b(?:no\s+consecutive|not\s+consecutive|back[\s-]+to[\s-]+back|at\s+most\s+\d+\s+(?:per|a)\s+day)\b",
            low,
        ):
            m_lim = re.search(r"at\s+most\s+(\d+)\s+(?:per|a)\s+day", low)
            c_code = courses[0] if courses else "ALL"
            if m_lim:
                c_mode, c_val = "max_per_day", int(m_lim.group(1))
            else:
                c_mode, c_val = "no_consecutive", 1
            rule = {
                "raw_text": clause,
                "summary": f"Course {c_code}: {c_mode.replace('_', ' ')}",
                "rule_type": "course_daily_rule",
                "course_code": c_code,
                "division_id": division_id,
                "session_type": session_type,
                "mode": c_mode,
                "value": c_val,
                "hardness": hardness,
            }

        # 5. Room rule
        elif room_id:
            if courses or division_id or faculty_id:
                r_mode = "forbid_room_for_target" if is_forbid else "require_room"
                target_desc = courses[0] if courses else (division_id or faculty_id)
                rule = {
                    "raw_text": clause,
                    "summary": f"{'Forbid' if r_mode == 'forbid_room_for_target' else 'Assign'} room {room_id} for {target_desc}",
                    "rule_type": "room_rule",
                    "room_id": room_id,
                    "mode": r_mode,
                    "course_code": courses[0] if courses else None,
                    "division_id": division_id,
                    "faculty_id": faculty_id,
                    "session_type": session_type,
                    "hardness": hardness,
                }
            else:
                rule = {
                    "raw_text": clause,
                    "summary": f"Room {room_id} unavailable" + (f" on {', '.join(DAY_NAMES[d] for d in days)}" if days else ""),
                    "rule_type": "room_rule",
                    "room_id": room_id,
                    "mode": "forbid_room_slots",
                    "days": days,
                    "periods": periods,
                    "start_time": start_time,
                    "end_time": end_time,
                    "hardness": hardness,
                }

        # 6. Faculty time rule
        elif faculty_id and (days or periods or start_time or end_time):
            day_txt = ", ".join(DAY_NAMES[d] for d in days) if days else "all days"
            time_txt = f"{start_time or '08:00'}-{end_time or '18:00'}" if (start_time or end_time) else (
                f"periods {periods}" if periods else "entire day"
            )
            action = "only teach" if mode == "require_only" else "unavailable"
            rule = {
                "raw_text": clause,
                "summary": f"Faculty {faculty_id} {action} ({day_txt}, {time_txt})",
                "rule_type": "faculty_time_rule",
                "faculty_id": faculty_id,
                "mode": mode,
                "days": days,
                "periods": periods,
                "start_time": start_time,
                "end_time": end_time,
                "session_type": session_type,
                "hardness": hardness,
            }

        # 7. Course time rule
        elif courses and (days or periods or start_time or end_time):
            day_txt = ", ".join(DAY_NAMES[d] for d in days) if days else "all days"
            time_txt = f"{start_time or '08:00'}-{end_time or '18:00'}" if (start_time or end_time) else (
                f"periods {periods}" if periods else "entire day"
            )
            action = "only allowed" if mode == "require_only" else "forbidden"
            rule = {
                "raw_text": clause,
                "summary": f"Course {courses[0]} ({session_type}) {action} ({day_txt}, {time_txt})",
                "rule_type": "course_time_rule",
                "course_code": courses[0],
                "division_id": division_id,
                "session_type": session_type,
                "mode": mode,
                "days": days,
                "periods": periods,
                "start_time": start_time,
                "end_time": end_time,
                "hardness": hardness,
            }

        # 8. Division / cohort time rule
        elif (division_id or session_type != "all") and (days or periods or start_time or end_time):
            target_div = division_id or "ALL"
            day_txt = ", ".join(DAY_NAMES[d] for d in days) if days else "all days"
            time_txt = f"{start_time or '08:00'}-{end_time or '18:00'}" if (start_time or end_time) else (
                f"periods {periods}" if periods else "entire day"
            )
            action = "only allowed" if mode == "require_only" else "no sessions"
            rule = {
                "raw_text": clause,
                "summary": f"{target_div} ({session_type}): {action} ({day_txt}, {time_txt})",
                "rule_type": "division_time_rule",
                "division_id": target_div,
                "session_type": session_type,
                "mode": mode,
                "days": days,
                "periods": periods,
                "start_time": start_time,
                "end_time": end_time,
                "hardness": hardness,
            }

        if rule is not None:
            rules.append(normalize_dynamic_rule(rule, idx))
        else:
            warnings.append(
                f"Could not map '{clause}' to a known faculty/course/division/room/time window. "
                "Try naming a faculty code (e.g. NM), course code (e.g. DS), room (e.g. L2), or division/year (e.g. SY D1) with a day or time."
            )

    return rules, warnings


def check_constraints_feasibility(
    rules: list[dict[str, Any]],
    problem: ProblemInstance | None,
    *,
    time_limit_s: float = 2.5,
) -> dict[str, Any]:
    """Quick candidate-pruning and CP-SAT presolve feasibility check for dynamic constraints."""
    if problem is None:
        return {
            "valid": bool(rules),
            "feasible": True,
            "feasibility_score": 80 if rules else 0,
            "explanation": "Parsed without an active problem snapshot; will be validated on next solve.",
            "conflicts": [],
        }

    if not rules:
        return {
            "valid": False,
            "feasible": False,
            "feasibility_score": 0,
            "explanation": "No valid constraint rules could be extracted.",
            "conflicts": ["No rules extracted"],
        }

    test_problem = copy.copy(problem)
    existing = list(getattr(problem, "dynamic_constraints", []) or [])
    test_problem.dynamic_constraints = existing + [normalize_dynamic_rule(r, i) for i, r in enumerate(rules)]

    requirements = expand_requirements(test_problem)
    candidates = build_candidates(test_problem, requirements)
    empty_reqs = [r for r in requirements if not candidates.get(r.id)]
    if empty_reqs:
        sample = ", ".join(f"{r.division_id}:{r.course_code}({r.session_type.value})" for r in empty_reqs[:4])
        return {
            "valid": True,
            "feasible": False,
            "feasibility_score": 0,
            "explanation": f"Hard conflict: {len(empty_reqs)} session(s) have zero valid time/room slots ({sample}). Try relaxing to Soft Preference or widening the time window.",
            "conflicts": [f"No valid slots for {r.division_id} / {r.course_code} ({r.session_type.value})" for r in empty_reqs[:6]],
        }

    # Fast CP-SAT feasibility probe
    try:
        from engine.solvers.cpsat import _build_model, _apply_baseline_objective, _solve_and_decode
        import time

        built = _build_model(test_problem)
        _apply_baseline_objective(built)
        sol, _ = _solve_and_decode(
            built, test_problem, time_limit_s=time_limit_s, warm_start=None,
            extra_solver_params={"num_search_workers": 4}, start_time=time.time(),
            stop_on_first=True,
        )
        if sol.status in ("OPTIMAL", "FEASIBLE"):
            return {
                "valid": True,
                "feasible": True,
                "feasibility_score": 100 if sol.status == "OPTIMAL" else 95,
                "explanation": f"Verified feasible by CP-SAT presolve in {sol.wall_clock_seconds:.2f}s.",
                "conflicts": [],
            }
        if sol.status == "INFEASIBLE":
            return {
                "valid": True,
                "feasible": False,
                "feasibility_score": 0,
                "explanation": "CP-SAT proved these hard constraints conflict with existing timetable limits. Consider switching conflicting rules to Soft Preference.",
                "conflicts": ["CP-SAT model infeasible under combined constraints"],
            }
        return {
            "valid": True,
            "feasible": True,
            "feasibility_score": 75,
            "explanation": "All sessions retain valid candidate slots; full solve will optimize placement within your time budget.",
            "conflicts": [],
        }
    except Exception as exc:
        return {
            "valid": True,
            "feasible": True,
            "feasibility_score": 80,
            "explanation": f"Candidate slots verified ({len(requirements)} sessions ready). Presolve note: {exc}",
            "conflicts": [],
        }


def parse_constraints_with_ai(
    text: str,
    problem: ProblemInstance | None = None,
    *,
    default_hardness: str = "auto",
    provider: str | None = None,
    api_key: str | None = None,
    check_feasibility: bool = True,
) -> dict[str, Any]:
    """Parse one or more natural-language constraints using AI (Gemini/Claude/OpenAI) with local NLP fallback."""
    clean_text = (text or "").strip()
    if not clean_text:
        return {
            "constraints": [],
            "parser_mode": "none",
            "model": "",
            "warnings": ["Please enter at least one constraint in the text area."],
            "feasibility": None,
        }

    context = _build_institution_context(problem)
    user_prompt = (
        f"{context}\n\n"
        f"Default hardness preference: {default_hardness}\n\n"
        f"USER CONSTRAINTS TEXT:\n{clean_text}"
    )

    # Determine provider order
    gemini_key = _get_api_key("GEMINI_API_KEY", api_key if provider == "gemini" else None) or _get_api_key("GOOGLE_API_KEY")
    anthropic_key = _get_api_key("ANTHROPIC_API_KEY", api_key if provider == "anthropic" else None)
    openai_key = _get_api_key("OPENAI_API_KEY", api_key if provider == "openai" else None)

    attempts: list[tuple[str, str, Any]] = []
    if provider == "gemini" and (api_key or gemini_key):
        attempts.append(("gemini", api_key or gemini_key, _call_gemini))
    elif provider == "anthropic" and (api_key or anthropic_key):
        attempts.append(("anthropic", api_key or anthropic_key, _call_anthropic))
    elif provider == "openai" and (api_key or openai_key):
        attempts.append(("openai", api_key or openai_key, _call_openai))
    elif provider != "local_nlp":
        if gemini_key:
            attempts.append(("gemini", gemini_key, _call_gemini))
        if anthropic_key:
            attempts.append(("anthropic", anthropic_key, _call_anthropic))
        if openai_key:
            attempts.append(("openai", openai_key, _call_openai))

    parsed_rules: list[dict[str, Any]] = []
    warnings: list[str] = []
    used_mode = "local_nlp"
    used_model = "Smart Rule Parser (Offline NLP)"

    for prov_name, key_val, caller in attempts:
        try:
            payload, model_used = caller(user_prompt, key_val)
            raw_list = payload.get("constraints") or []
            warnings.extend(str(w) for w in (payload.get("warnings") or []) if w)
            for idx, item in enumerate(raw_list):
                grounded = _ground_rule_to_problem(dict(item), problem)
                if default_hardness in ("hard", "soft"):
                    grounded["hardness"] = default_hardness
                norm = normalize_dynamic_rule(grounded, idx)
                norm["parser_mode"] = prov_name
                parsed_rules.append(norm)
            if parsed_rules:
                used_mode = prov_name
                used_model = model_used
                break
        except Exception as exc:
            warnings.append(f"{prov_name} AI call fell back to local parser: {exc}")

    if not parsed_rules:
        local_rules, local_warnings = _parse_constraints_local(clean_text, problem, default_hardness=default_hardness)
        for r in local_rules:
            r["parser_mode"] = "local_nlp"
        parsed_rules = local_rules
        warnings.extend(local_warnings)

    feasibility = check_constraints_feasibility(parsed_rules, problem) if check_feasibility else None

    return {
        "constraints": parsed_rules,
        "parser_mode": used_mode,
        "model": used_model,
        "warnings": warnings,
        "feasibility": feasibility,
    }


def evaluate_constraint_feasibility(constraint_query: str, problem_data: Any) -> dict[str, Any]:
    """Back-compat wrapper used by POST /api/constraints/evaluate."""
    problem = problem_data if isinstance(problem_data, ProblemInstance) else None
    result = parse_constraints_with_ai(constraint_query, problem=problem, check_feasibility=True)
    feas = result.get("feasibility") or {}
    return {
        "valid": bool(result["constraints"]),
        "feasibility_score": feas.get("feasibility_score", 0),
        "explanation": feas.get("explanation", " ".join(result.get("warnings") or [])),
        "error": None if result["constraints"] else (result["warnings"][0] if result["warnings"] else "Parse failed"),
        "constraints": result["constraints"],
        "parser_mode": result["parser_mode"],
        "model": result["model"],
    }


# ---------------------------------------------------------------------------
# Universal File & Document Extraction (Word .docx/.doc, PDF, Excel, CSV, TXT, Images, etc.)
# ---------------------------------------------------------------------------
def _extract_docx_text(data: bytes) -> str:
    """Extract paragraphs and table rows from a .docx file (uses python-docx if present, else stdlib XML)."""
    try:
        import docx  # type: ignore

        doc = docx.Document(io.BytesIO(data))
        lines: list[str] = []
        for p in doc.paragraphs:
            t = p.text.strip()
            if t:
                lines.append(t)
        for tbl in doc.tables:
            for row in tbl.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells if c.text.strip()]
                if cells:
                    lines.append(" | ".join(cells))
        return "\n".join(lines)
    except ImportError:
        pass

    lines = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml_names = [
            n for n in zf.namelist()
            if n == "word/document.xml" or re.match(r"^word/(?:header|footer)\d*\.xml$", n)
        ]
        # Put document.xml first
        xml_names.sort(key=lambda n: (0 if n == "word/document.xml" else 1, n))
        w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        for name in xml_names:
            root = ET.fromstring(zf.read(name))
            for para in root.iter(f"{w_ns}p"):
                chunks = [el.text for el in para.iter(f"{w_ns}t") if el.text]
                line = "".join(chunks).strip()
                if line:
                    lines.append(line)
    return "\n".join(lines)


def _extract_odt_text(data: bytes) -> str:
    lines: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        if "content.xml" not in zf.namelist():
            return ""
        root = ET.fromstring(zf.read("content.xml"))
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag in ("p", "h"):
                txt = "".join(elem.itertext()).strip()
                if txt:
                    lines.append(txt)
    return "\n".join(lines)


def _extract_pdf_text(data: bytes) -> str:
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(data))
    pages = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(p.strip() for p in pages if p.strip())


def _extract_xlsx_text(data: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    lines: list[str] = []
    for sheet in wb.worksheets:
        for row in sheet.iter_rows(values_only=True):
            vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
            if vals:
                lines.append(" | ".join(vals))
    wb.close()
    return "\n".join(lines)


def _extract_rtf_text(raw: str) -> str:
    # Strip RTF destinations and control words
    cleaned = re.sub(r"\{\\(?:fonttbl|colortbl|stylesheet|info|pict|object)[^{}]*\}", "", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"\\par\b|\\line\b", "\n", cleaned)
    cleaned = re.sub(r"\\[a-zA-Z]+-?\d*\s?", "", cleaned)
    cleaned = cleaned.replace("{", "").replace("}", "")
    return "\n".join(line.strip() for line in cleaned.splitlines() if line.strip())


def _extract_legacy_binary_strings(data: bytes) -> str:
    """Best-effort readable text extraction for legacy .doc or unknown binary files."""
    # Try UTF-16LE runs first (Word .doc stores text in UTF-16LE or CP1252)
    u16_runs = re.findall(rb"(?:[\x20-\x7e\r\n]\x00){8,}", data)
    decoded_runs: list[str] = []
    for run in u16_runs:
        try:
            s = run.decode("utf-16le", errors="ignore").strip()
            if len(s) >= 8 and sum(c.isalpha() for c in s) >= 4:
                decoded_runs.append(s)
        except Exception:
            pass
    if decoded_runs:
        return "\n".join(decoded_runs)

    ascii_runs = re.findall(rb"[\x20-\x7e\r\n\t]{8,}", data)
    lines = []
    for run in ascii_runs:
        s = run.decode("latin-1", errors="ignore").strip()
        if sum(c.isalpha() for c in s) >= 4:
            lines.append(s)
    return "\n".join(lines)


def _detect_image_mime(data: bytes, ext: str) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    ext_map = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }
    return ext_map.get(ext)


def extract_text_from_file(data: bytes, filename: str = "", content_type: str = "") -> dict[str, Any]:
    """Extract text or visual MIME metadata from Word (.docx/.doc), PDF, Excel, CSV, TXT, or images."""
    ext = Path(filename).suffix.lower() if filename else ""

    # 1. Image check
    img_mime = _detect_image_mime(data, ext)
    if img_mime and ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ""):
        return {"text": "", "file_type": "image", "mime": img_mime, "is_visual": True}

    # 2. PDF check
    if data.startswith(b"%PDF-") or ext == ".pdf":
        text = ""
        try:
            text = _extract_pdf_text(data)
        except Exception:
            text = ""
        return {
            "text": text,
            "file_type": "pdf",
            "mime": "application/pdf",
            "is_visual": not bool(text.strip()),
        }

    # 3. ZIP-based Office formats (.docx, .xlsx, .odt)
    if data.startswith(b"PK\x03\x04") or ext in (".docx", ".xlsx", ".xlsm", ".odt"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
        except Exception:
            names = set()

        if "word/document.xml" in names or ext == ".docx":
            return {"text": _extract_docx_text(data), "file_type": "docx", "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "is_visual": False}
        if "xl/workbook.xml" in names or ext in (".xlsx", ".xlsm"):
            return {"text": _extract_xlsx_text(data), "file_type": "xlsx", "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "is_visual": False}
        if "content.xml" in names or ext == ".odt":
            return {"text": _extract_odt_text(data), "file_type": "odt", "mime": "application/vnd.oasis.opendocument.text", "is_visual": False}

    # 4. CSV / TSV
    if ext in (".csv", ".tsv"):
        decoded = data.decode("utf-8-sig", errors="replace")
        delim = "\t" if ext == ".tsv" else ","
        rows = [" | ".join(col.strip() for col in row if col.strip()) for row in csv.reader(io.StringIO(decoded), delimiter=delim)]
        return {"text": "\n".join(r for r in rows if r), "file_type": ext.lstrip("."), "mime": "text/csv", "is_visual": False}

    # 5. RTF
    if data.lstrip().startswith(b"{\\rtf") or ext == ".rtf":
        return {"text": _extract_rtf_text(data.decode("latin-1", errors="replace")), "file_type": "rtf", "mime": "application/rtf", "is_visual": False}

    # 6. HTML / XML
    if ext in (".html", ".htm", ".xml"):
        raw = data.decode("utf-8-sig", errors="replace")
        raw = re.sub(r"<(?:br|p|div|li|tr|h[1-6])[^>]*>", "\n", raw, flags=re.IGNORECASE)
        raw = re.sub(r"<[^>]+>", " ", raw)
        text = html.unescape(raw)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
        return {"text": "\n".join(lines), "file_type": ext.lstrip("."), "mime": "text/html", "is_visual": False}

    # 7. Legacy .doc (OLE2 binary)
    if data.startswith(b"\xd0\xcf\x11\xe0") or ext == ".doc":
        return {"text": _extract_legacy_binary_strings(data), "file_type": "doc", "mime": "application/msword", "is_visual": False}

    # 8. Plain text / Markdown / JSON / YAML / generic UTF-8 or UTF-16 text
    if b"\x00" not in data[:4096] or data.startswith((b"\xff\xfe", b"\xfe\xff")):
        for enc in ("utf-8-sig", "utf-16", "latin-1"):
            try:
                text = data.decode(enc)
                return {"text": text.strip(), "file_type": ext.lstrip(".") or "text", "mime": content_type or "text/plain", "is_visual": False}
            except UnicodeDecodeError:
                continue

    # 9. Generic binary fallback
    return {"text": _extract_legacy_binary_strings(data), "file_type": ext.lstrip(".") or "binary", "mime": content_type or "application/octet-stream", "is_visual": False}


def _call_gemini_visual(data: bytes, mime: str, prompt: str, api_key: str) -> tuple[dict[str, Any], str]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    model_name = "gemini-2.5-flash"
    resp = client.models.generate_content(
        model=model_name,
        contents=[
            types.Part.from_bytes(data=data, mime_type=mime),
            prompt,
        ],
        config=types.GenerateContentConfig(
            system_instruction=_LLM_SYSTEM_PROMPT,
            temperature=0.1,
            response_mime_type="application/json",
        ),
    )
    return _extract_json_payload(resp.text or "{}"), model_name


def _call_anthropic_visual(data: bytes, mime: str, prompt: str, api_key: str) -> tuple[dict[str, Any], str]:
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    model_name = "claude-sonnet-4-20250514"
    b64 = base64.standard_b64encode(data).decode("utf-8")
    if mime == "application/pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
    else:
        block = {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}
    msg = client.messages.create(
        model=model_name,
        max_tokens=2048,
        system=_LLM_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": [block, {"type": "text", "text": prompt}]}],
    )
    text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text")
    return _extract_json_payload(text), model_name


def _call_openai_visual(data: bytes, mime: str, prompt: str, api_key: str) -> tuple[dict[str, Any], str]:
    if mime == "application/pdf":
        raise RuntimeError("OpenAI vision endpoint here expects an image; convert PDF or use Gemini/Claude.")
    import openai

    client = openai.OpenAI(api_key=api_key)
    model_name = "gpt-4o-mini"
    b64 = base64.standard_b64encode(data).decode("utf-8")
    resp = client.chat.completions.create(
        model=model_name,
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _LLM_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            },
        ],
    )
    content = resp.choices[0].message.content or "{}"
    return _extract_json_payload(content), model_name


def parse_constraints_from_file(
    data: bytes,
    filename: str = "",
    content_type: str = "",
    *,
    problem: ProblemInstance | None = None,
    default_hardness: str = "auto",
    provider: str | None = None,
    api_key: str | None = None,
    check_feasibility: bool = True,
) -> dict[str, Any]:
    """Extract constraints from an uploaded file (Word, PDF, Excel, CSV, TXT, or image) using AI."""
    extracted = extract_text_from_file(data, filename=filename, content_type=content_type)
    text = (extracted.get("text") or "").strip()
    file_type = extracted.get("file_type", "unknown")
    mime = extracted.get("mime", "")

    if text:
        parsed = parse_constraints_with_ai(
            text,
            problem=problem,
            default_hardness=default_hardness,
            provider=provider,
            api_key=api_key,
            check_feasibility=check_feasibility,
        )
        parsed["extracted_text"] = text[:8000]
        parsed["file_type"] = file_type
        parsed["filename"] = filename
        return parsed

    # Visual / scanned PDF or image path
    if extracted.get("is_visual") and mime:
        context = _build_institution_context(problem)
        prompt = (
            f"{context}\n\n"
            f"Default hardness preference: {default_hardness}\n\n"
            f"Read all timetable constraints or scheduling rules shown in the attached {file_type} file ({filename})."
        )
        gemini_key = _get_api_key("GEMINI_API_KEY", api_key if provider == "gemini" else None) or _get_api_key("GOOGLE_API_KEY")
        anthropic_key = _get_api_key("ANTHROPIC_API_KEY", api_key if provider == "anthropic" else None)
        openai_key = _get_api_key("OPENAI_API_KEY", api_key if provider == "openai" else None)

        attempts: list[tuple[str, str, Any]] = []
        if provider == "gemini" and (api_key or gemini_key):
            attempts.append(("gemini", api_key or gemini_key, _call_gemini_visual))
        elif provider == "anthropic" and (api_key or anthropic_key):
            attempts.append(("anthropic", api_key or anthropic_key, _call_anthropic_visual))
        elif provider == "openai" and (api_key or openai_key):
            attempts.append(("openai", api_key or openai_key, _call_openai_visual))
        elif provider != "local_nlp":
            if gemini_key:
                attempts.append(("gemini", gemini_key, _call_gemini_visual))
            if anthropic_key:
                attempts.append(("anthropic", anthropic_key, _call_anthropic_visual))
            if openai_key:
                attempts.append(("openai", openai_key, _call_openai_visual))

        parsed_rules: list[dict[str, Any]] = []
        warnings: list[str] = []
        used_mode = "none"
        used_model = ""

        for prov_name, key_val, caller in attempts:
            try:
                payload, model_used = caller(data, mime, prompt, key_val)
                raw_list = payload.get("constraints") or []
                warnings.extend(str(w) for w in (payload.get("warnings") or []) if w)
                for idx, item in enumerate(raw_list):
                    grounded = _ground_rule_to_problem(dict(item), problem)
                    if default_hardness in ("hard", "soft"):
                        grounded["hardness"] = default_hardness
                    norm = normalize_dynamic_rule(grounded, idx)
                    norm["parser_mode"] = prov_name
                    parsed_rules.append(norm)
                if parsed_rules:
                    used_mode = prov_name
                    used_model = model_used
                    break
            except Exception as exc:
                warnings.append(f"{prov_name} vision call failed: {exc}")

        if not attempts and not parsed_rules:
            warnings.append(
                f"'{filename}' is a scanned {file_type} / image with no text layer. "
                "Add a Gemini, Anthropic, or OpenAI API key to read constraints from images, or upload a Word (.docx), digital PDF, Excel, CSV, or text file."
            )

        feasibility = check_constraints_feasibility(parsed_rules, problem) if (check_feasibility and parsed_rules) else None
        return {
            "constraints": parsed_rules,
            "parser_mode": used_mode,
            "model": used_model,
            "warnings": warnings,
            "feasibility": feasibility,
            "extracted_text": "\n".join(r.get("raw_text") or r.get("summary") or "" for r in parsed_rules),
            "file_type": file_type,
            "filename": filename,
        }

    return {
        "constraints": [],
        "parser_mode": "none",
        "model": "",
        "warnings": [f"No readable constraint text could be extracted from '{filename}' ({file_type})."],
        "feasibility": None,
        "extracted_text": "",
        "file_type": file_type,
        "filename": filename,
    }
