"""Structured dynamic constraints: schema normalization, candidate filtering, CP-SAT enforcement, and scoring.

Keeps core constraint logic inside `engine/` with zero web framework dependencies so both the
standalone solvers/pipeline and the FastAPI platform share one single source of truth.
"""
from __future__ import annotations

import re
from typing import Any

from engine.models import ProblemInstance, SessionRequirement, SessionType, Solution, expand_requirements
from engine.solvers.candidates import NO_ROOM

VALID_RULE_TYPES = frozenset({
    "faculty_time_rule",
    "faculty_load_rule",
    "course_time_rule",
    "division_time_rule",
    "room_rule",
    "course_pairing_rule",
    "course_daily_rule",
    "pin_session_rule",
})

DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _parse_hhmm_minutes(val: Any) -> int | None:
    """Convert '08:00', '8:00', '14:30', '2:00 PM' -> minutes from midnight, or None."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip().upper()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?$", s)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or "0")
    ampm = m.group(3)
    if ampm == "PM" and hour < 12:
        hour += 12
    elif ampm == "AM" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _normalize_hhmm(val: Any) -> str:
    mins = _parse_hhmm_minutes(val)
    if mins is None:
        return ""
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _coerce_int_list(vals: Any) -> list[int]:
    if not vals:
        return []
    out: list[int] = []
    for v in vals:
        try:
            iv = int(v)
            if iv not in out:
                out.append(iv)
        except (TypeError, ValueError):
            continue
    return sorted(out)


def normalize_dynamic_rule(raw: dict[str, Any], idx: int = 0) -> dict[str, Any]:
    """Normalize a dynamic constraint dict into canonical schema."""
    rule = dict(raw or {})
    rule_type = str(rule.get("rule_type") or "faculty_time_rule").strip()
    if rule_type not in VALID_RULE_TYPES:
        rule_type = "faculty_time_rule"

    hardness = str(rule.get("hardness") or "hard").strip().lower()
    if hardness not in ("hard", "soft"):
        hardness = "hard"

    try:
        weight = float(rule.get("weight", 250.0))
    except (TypeError, ValueError):
        weight = 250.0
    weight = max(1.0, min(10000.0, weight))

    normalized: dict[str, Any] = {
        "id": str(rule.get("id") or f"dc_{idx + 1}"),
        "raw_text": str(rule.get("raw_text") or "").strip(),
        "summary": str(rule.get("summary") or rule.get("raw_text") or "").strip(),
        "rule_type": rule_type,
        "hardness": hardness,
        "weight": weight,
        "enabled": bool(rule.get("enabled", True)),
        "days": _coerce_int_list(rule.get("days")),
        "periods": _coerce_int_list(rule.get("periods")),
        "start_time": _normalize_hhmm(rule.get("start_time")),
        "end_time": _normalize_hhmm(rule.get("end_time")),
        "mode": str(rule.get("mode") or "forbid").strip().lower(),
        "session_type": str(rule.get("session_type") or "all").strip(),
    }

    for key in ("faculty_id", "course_code", "division_id", "room_id", "metric"):
        val = rule.get(key)
        normalized[key] = str(val).strip() if val not in (None, "") else None

    if "course_codes" in rule and isinstance(rule["course_codes"], (list, tuple)):
        normalized["course_codes"] = [str(c).strip() for c in rule["course_codes"] if str(c).strip()]
    else:
        normalized["course_codes"] = []

    if rule.get("value") is not None:
        try:
            normalized["value"] = int(rule["value"])
        except (TypeError, ValueError):
            normalized["value"] = None
    else:
        normalized["value"] = None

    if rule.get("day") is not None:
        try:
            normalized["day"] = int(rule["day"])
        except (TypeError, ValueError):
            normalized["day"] = None
    else:
        normalized["day"] = None

    if rule.get("period") is not None:
        try:
            normalized["period"] = int(rule["period"])
        except (TypeError, ValueError):
            normalized["period"] = None
    else:
        normalized["period"] = None

    return normalized


def _unqualify(identifier: str | None) -> str:
    if not identifier:
        return ""
    return identifier.rsplit("::", 1)[-1]


def _matches_faculty(req_fid: str | None, target_fid: str | None) -> bool:
    if not target_fid or target_fid.upper() == "ALL":
        return bool(req_fid)
    if not req_fid:
        return False
    return req_fid.strip().upper() == target_fid.strip().upper()


def _matches_course(req_code: str, target_code: str | None) -> bool:
    if not target_code or target_code.upper() == "ALL":
        return True
    tc = target_code.strip().upper()
    rc = req_code.strip().upper()
    return rc == tc or _unqualify(rc) == _unqualify(tc)


def _matches_division(req_div_id: str, target_div: str | None, divisions_by_id: dict[str, Any]) -> bool:
    if not target_div or target_div.upper() == "ALL":
        return True
    td = target_div.strip().upper()
    rd = req_div_id.strip().upper()
    if rd == td or _unqualify(rd) == _unqualify(td):
        return True

    div_obj = divisions_by_id.get(req_div_id)
    sem = getattr(div_obj, "semester", None) if div_obj else None

    # Year-level matching: "SY", "TY", "BTECH", "SEM3", etc.
    year_checks = {
        "SY": ("SY", "SEM3", "SEM4"),
        "SE": ("SY", "SEM3", "SEM4"),
        "TY": ("TY", "SEM5", "SEM6"),
        "TE": ("TY", "SEM5", "SEM6"),
        "BTECH": ("BTECH", "BE", "SEM7", "SEM8"),
        "BE": ("BTECH", "BE", "SEM7", "SEM8"),
    }
    tokens = [tok for tok in re.split(r"[\s:]+", td) if tok]
    if len(tokens) == 1 and tokens[0] in year_checks:
        markers = year_checks[tokens[0]]
        if any(m in rd for m in markers):
            return True
        if tokens[0] in ("SY", "SE") and sem in (3, 4):
            return True
        if tokens[0] in ("TY", "TE") and sem in (5, 6):
            return True
        if tokens[0] in ("BTECH", "BE") and sem in (7, 8):
            return True
        return False

    if len(tokens) == 2 and tokens[0] in year_checks:
        year_ok = _matches_division(req_div_id, tokens[0], divisions_by_id)
        div_ok = _unqualify(rd) == _unqualify(tokens[1])
        return year_ok and div_ok

    if re.fullmatch(r"SEM[1-8]", td):
        sem_num = int(td[3:])
        return td in rd or sem == sem_num

    return False


def _matches_session_type(req: SessionRequirement, target_st: str | None) -> bool:
    if req.is_break:
        return False
    if not target_st or target_st.lower() in ("all", "any", ""):
        return True
    st = target_st.strip().lower()
    if st in ("lecture", "lectures", "class", "classes"):
        st = "theory"
    elif st in ("lab", "labs", "practicals"):
        st = "practical"
    elif st in ("tut", "tutorials"):
        st = "tutorial"
    return req.session_type.value.lower() == st


def _slot_matches_window(ts, rule: dict[str, Any]) -> bool:
    """True if TimeSlot `ts` falls inside the rule's (days, periods, start_time..end_time) window."""
    days = rule.get("days") or []
    if days and ts.day not in days:
        return False

    periods = rule.get("periods") or []
    if periods and ts.period not in periods:
        return False

    start_min = _parse_hhmm_minutes(rule.get("start_time"))
    end_min = _parse_hhmm_minutes(rule.get("end_time"))
    ts_start = _parse_hhmm_minutes(ts.start)
    ts_end = _parse_hhmm_minutes(ts.end)

    if start_min is not None and end_min is not None and ts_start is not None and ts_end is not None:
        # Slot overlaps [start_min, end_min)
        if not (ts_start < end_min and ts_end > start_min):
            return False
    elif start_min is not None and ts_start is not None:
        # "from/after start_time" -> slot starts at or after start_min (or overlaps past it)
        if ts_start < start_min and (ts_end is None or ts_end <= start_min):
            return False
    elif end_min is not None and ts_end is not None:
        # "before end_time" -> slot ends at or before end_min
        if ts_end > end_min and (ts_start is None or ts_start >= end_min):
            return False

    return True


def matching_slot_ids_for_rule(problem: ProblemInstance, rule: dict[str, Any]) -> set[int]:
    """Return all TimeSlot.id matching the rule's day/period/time window."""
    return {ts.id for ts in problem.time_slots if _slot_matches_window(ts, rule)}


def _candidate_violates_time_rule(occ_ids: list[int], window_slots: set[int], mode: str) -> bool:
    if mode == "require_only":
        # Every occupied slot must stay inside the allowed window
        return any(sid not in window_slots for sid in occ_ids)
    # Default "forbid": cannot touch any forbidden slot
    return any(sid in window_slots for sid in occ_ids)


def candidate_violates_single_rule(
    req: SessionRequirement,
    occ_ids: list[int],
    room_id: str,
    problem: ProblemInstance,
    rule: dict[str, Any],
    window_slots: set[int] | None = None,
) -> bool:
    """Check whether a single candidate placement (req, occ_ids, room_id) violates a candidate-level rule."""
    if not rule.get("enabled", True):
        return False
    if req.is_break:
        return False

    rtype = rule.get("rule_type")
    divisions_by_id = problem.division_by_id()
    if window_slots is None:
        window_slots = matching_slot_ids_for_rule(problem, rule)

    if rtype == "faculty_time_rule":
        if not _matches_faculty(req.faculty_id, rule.get("faculty_id")):
            return False
        if not _matches_session_type(req, rule.get("session_type")):
            return False
        return _candidate_violates_time_rule(occ_ids, window_slots, rule.get("mode", "forbid"))

    if rtype == "course_time_rule":
        if not _matches_course(req.course_code, rule.get("course_code")):
            return False
        if rule.get("division_id") and not _matches_division(req.division_id, rule.get("division_id"), divisions_by_id):
            return False
        if not _matches_session_type(req, rule.get("session_type")):
            return False
        return _candidate_violates_time_rule(occ_ids, window_slots, rule.get("mode", "forbid"))

    if rtype == "division_time_rule":
        if not _matches_division(req.division_id, rule.get("division_id"), divisions_by_id):
            return False
        if not _matches_session_type(req, rule.get("session_type")):
            return False
        return _candidate_violates_time_rule(occ_ids, window_slots, rule.get("mode", "forbid"))

    if rtype == "room_rule":
        target_room = rule.get("room_id")
        if not target_room:
            return False
        mode = rule.get("mode", "forbid_room_slots")
        room_match = room_id.strip().upper() == target_room.strip().upper()

        if mode == "forbid_room_slots":
            if not room_match:
                return False
            return any(sid in window_slots for sid in occ_ids)

        applies = True
        if rule.get("course_code"):
            applies = applies and _matches_course(req.course_code, rule.get("course_code"))
        if rule.get("division_id"):
            applies = applies and _matches_division(req.division_id, rule.get("division_id"), divisions_by_id)
        if rule.get("faculty_id"):
            applies = applies and _matches_faculty(req.faculty_id, rule.get("faculty_id"))
        if not _matches_session_type(req, rule.get("session_type")):
            applies = False
        if not applies:
            return False

        if mode == "require_room":
            # Only enforce when room_id is not NO_ROOM (or if the requirement actually needs a room)
            if room_id == NO_ROOM and req.room_type == "none":
                return False
            return not room_match
        if mode == "forbid_room_for_target":
            return room_match

    return False


def is_candidate_allowed_by_hard_dynamic_rules(
    req: SessionRequirement,
    occ_ids: list[int],
    room_id: str,
    problem: ProblemInstance,
    rules: list[dict[str, Any]] | None = None,
) -> bool:
    """Used by `candidates.py` to prune placements forbidden by HARD candidate-level dynamic rules."""
    raw_rules = rules if rules is not None else getattr(problem, "dynamic_constraints", [])
    if not raw_rules:
        return True
    for idx, raw in enumerate(raw_rules):
        rule = normalize_dynamic_rule(raw, idx)
        if not rule["enabled"] or rule["hardness"] != "hard":
            continue
        if rule["rule_type"] in ("faculty_time_rule", "course_time_rule", "division_time_rule", "room_rule"):
            if candidate_violates_single_rule(req, occ_ids, room_id, problem, rule):
                return False
    return True


def apply_dynamic_constraints(
    model,
    problem: ProblemInstance,
    candidates: dict[str, list[tuple[int, list[int], int, str]]],
    x: dict[tuple[str, int, str], Any],
) -> tuple[dict[str, list], dict[str, int]]:
    """Apply all enabled dynamic constraints to a CP-SAT model.

    Returns:
        soft_terms_by_key: {"dynamic:<rule_id>": [weighted penalty terms...]}
        stats: {"hard_rules": int, "soft_rules": int, "constraints_added": int}
    """
    raw_rules = getattr(problem, "dynamic_constraints", None) or []
    soft_terms_by_key: dict[str, list] = {}
    stats = {"hard_rules": 0, "soft_rules": 0, "constraints_added": 0}
    if not raw_rules:
        return soft_terms_by_key, stats

    requirements = expand_requirements(problem)
    divisions_by_id = problem.division_by_id()
    time_slots_by_id = {t.id: t for t in problem.time_slots}
    days_map: dict[int, list] = {}
    for ts in problem.time_slots:
        days_map.setdefault(ts.day, []).append(ts)
    for d in days_map:
        days_map[d].sort(key=lambda t: t.period)

    for idx, raw in enumerate(raw_rules):
        rule = normalize_dynamic_rule(raw, idx)
        if not rule["enabled"]:
            continue

        rtype = rule["rule_type"]
        is_hard = rule["hardness"] == "hard"
        weight = int(round(rule["weight"]))
        rule_key = f"dynamic:{rule['id']}"
        soft_bucket: list = []

        if is_hard:
            stats["hard_rules"] += 1
        else:
            stats["soft_rules"] += 1

        # 1. Candidate-level rules (hard prunes or soft penalty on violating vars)
        if rtype in ("faculty_time_rule", "course_time_rule", "division_time_rule", "room_rule"):
            window_slots = matching_slot_ids_for_rule(problem, rule)
            for req in requirements:
                for (start_id, occ_ids, _day, room_id) in candidates.get(req.id, []):
                    var = x.get((req.id, start_id, room_id))
                    if var is None:
                        continue
                    if candidate_violates_single_rule(req, occ_ids, room_id, problem, rule, window_slots):
                        if is_hard:
                            model.Add(var == 0)
                            stats["constraints_added"] += 1
                        else:
                            soft_bucket.append(weight * var)

        # 2. Faculty load rules
        elif rtype == "faculty_load_rule":
            metric = (rule.get("metric") or "max_daily_hours").lower()
            target_fid = rule.get("faculty_id")
            val = rule.get("value")
            if val is None:
                val = 4 if metric == "max_daily_hours" else (2 if metric == "max_consecutive" else 1)

            fids = sorted({
                req.faculty_id for req in requirements
                if req.faculty_id and _matches_faculty(req.faculty_id, target_fid)
            })
            for fid in fids:
                if metric == "max_daily_hours":
                    target_days = rule["days"] or sorted(days_map.keys())
                    for day in target_days:
                        terms = []
                        for req in requirements:
                            if req.faculty_id != fid or req.is_break:
                                continue
                            for (start_id, _occ, d, room_id) in candidates.get(req.id, []):
                                if d == day:
                                    var = x.get((req.id, start_id, room_id))
                                    if var is not None:
                                        terms.append((var, req.duration_slots))
                        if terms:
                            expr = sum(v * d for v, d in terms)
                            if is_hard:
                                model.Add(expr <= val)
                                stats["constraints_added"] += 1
                            else:
                                slack = model.NewIntVar(0, 20, f"dc_fload_{idx}_{fid}_{day}")
                                model.Add(expr <= val + slack)
                                soft_bucket.append(weight * slack)

                elif metric == "max_consecutive":
                    target_days = rule["days"] or sorted(days_map.keys())
                    slot_terms: dict[int, list] = {}
                    for req in requirements:
                        if req.faculty_id != fid or req.is_break:
                            continue
                        for (start_id, occ_ids, _d, room_id) in candidates.get(req.id, []):
                            var = x.get((req.id, start_id, room_id))
                            if var is not None:
                                for sid in occ_ids:
                                    slot_terms.setdefault(sid, []).append(var)
                    for day in target_days:
                        d_slots = days_map.get(day, [])
                        for start in range(len(d_slots) - val):
                            win = d_slots[start:start + val + 1]
                            w_terms = [v for ts in win for v in slot_terms.get(ts.id, [])]
                            if w_terms:
                                if is_hard:
                                    model.Add(sum(w_terms) <= val)
                                    stats["constraints_added"] += 1
                                else:
                                    slack = model.NewIntVar(0, len(win), f"dc_fcon_{idx}_{fid}_{day}_{start}")
                                    model.Add(sum(w_terms) <= val + slack)
                                    soft_bucket.append(weight * slack)

                elif metric == "min_free_days":
                    work_vars = []
                    for day in sorted(days_map.keys()):
                        d_vars = []
                        for req in requirements:
                            if req.faculty_id != fid or req.is_break:
                                continue
                            for (start_id, _occ, d, room_id) in candidates.get(req.id, []):
                                if d == day:
                                    var = x.get((req.id, start_id, room_id))
                                    if var is not None:
                                        d_vars.append(var)
                        if d_vars:
                            wvar = model.NewBoolVar(f"dc_fwork_{idx}_{fid}_{day}")
                            model.Add(sum(d_vars) >= 1).OnlyEnforceIf(wvar)
                            model.Add(sum(d_vars) == 0).OnlyEnforceIf(wvar.Not())
                            work_vars.append(wvar)
                    max_work_days = max(0, problem.days_per_week - int(val))
                    if work_vars:
                        if is_hard:
                            model.Add(sum(work_vars) <= max_work_days)
                            stats["constraints_added"] += 1
                        else:
                            slack = model.NewIntVar(0, problem.days_per_week, f"dc_ffree_{idx}_{fid}")
                            model.Add(sum(work_vars) <= max_work_days + slack)
                            soft_bucket.append(weight * slack)

        # 3. Course pairing rules (concurrent, no_overlap, different_days)
        elif rtype == "course_pairing_rule":
            codes = rule.get("course_codes") or []
            mode = rule.get("mode", "no_overlap")
            target_div = rule.get("division_id")
            if len(codes) >= 2:
                matching_reqs = [
                    r for r in requirements
                    if not r.is_break
                    and _matches_division(r.division_id, target_div, divisions_by_id)
                    and any(_matches_course(r.course_code, c) for c in codes)
                    and _matches_session_type(r, rule.get("session_type"))
                ]
                if mode == "no_overlap":
                    # Per occupied slot, at most 1 course among `codes` active (per division if scoped or overall)
                    by_slot: dict[int, list] = {}
                    for req in matching_reqs:
                        for (start_id, occ_ids, _d, room_id) in candidates.get(req.id, []):
                            var = x.get((req.id, start_id, room_id))
                            if var is not None:
                                for sid in occ_ids:
                                    by_slot.setdefault(sid, []).append(var)
                    for sid, vars_ in by_slot.items():
                        if len(vars_) > 1:
                            if is_hard:
                                model.Add(sum(vars_) <= 1)
                                stats["constraints_added"] += 1
                            else:
                                slack = model.NewIntVar(0, len(vars_), f"dc_nov_{idx}_{sid}")
                                model.Add(sum(vars_) <= 1 + slack)
                                soft_bucket.append(weight * slack)

                elif mode == "different_days":
                    by_day: dict[int, list] = {}
                    seen_bg: set[str] = set()
                    for req in matching_reqs:
                        if req.batch_group_id:
                            if req.batch_group_id in seen_bg:
                                continue
                            seen_bg.add(req.batch_group_id)
                        for (start_id, _occ, day, room_id) in candidates.get(req.id, []):
                            var = x.get((req.id, start_id, room_id))
                            if var is not None:
                                by_day.setdefault(day, []).append(var)
                    for day, vars_ in by_day.items():
                        if len(vars_) > 1:
                            if is_hard:
                                model.Add(sum(vars_) <= 1)
                                stats["constraints_added"] += 1
                            else:
                                slack = model.NewIntVar(0, len(vars_), f"dc_dday_{idx}_{day}")
                                model.Add(sum(vars_) <= 1 + slack)
                                soft_bucket.append(weight * slack)

                elif mode == "concurrent":
                    # Synchronize session k of course 0 with session k of courses 1..n
                    by_course: dict[str, list[SessionRequirement]] = {}
                    for req in matching_reqs:
                        for c in codes:
                            if _matches_course(req.course_code, c):
                                by_course.setdefault(c.upper(), []).append(req)
                                break
                    lists = [by_course[c.upper()] for c in codes if c.upper() in by_course]
                    if len(lists) >= 2:
                        base = lists[0]
                        for other in lists[1:]:
                            for k in range(min(len(base), len(other))):
                                r1, r2 = base[k], other[k]
                                all_sids = {c[0] for c in candidates.get(r1.id, [])} | {c[0] for c in candidates.get(r2.id, [])}
                                for sid in all_sids:
                                    v1 = [x[(r1.id, s, r)] for (s, _, _, r) in candidates.get(r1.id, []) if s == sid and (r1.id, s, r) in x]
                                    v2 = [x[(r2.id, s, r)] for (s, _, _, r) in candidates.get(r2.id, []) if s == sid and (r2.id, s, r) in x]
                                    if is_hard:
                                        model.Add(sum(v1) == sum(v2))
                                        stats["constraints_added"] += 1
                                    else:
                                        diff = model.NewIntVar(0, 1, f"dc_conc_{idx}_{k}_{sid}")
                                        model.Add(sum(v1) - sum(v2) <= diff)
                                        model.Add(sum(v2) - sum(v1) <= diff)
                                        soft_bucket.append(weight * diff)

        # 4. Course daily rules (no_consecutive / max_per_day)
        elif rtype == "course_daily_rule":
            target_course = rule.get("course_code")
            target_div = rule.get("division_id")
            mode = rule.get("mode", "no_consecutive")
            limit = int(rule.get("value") or 1)
            matching_reqs = [
                r for r in requirements
                if not r.is_break
                and _matches_course(r.course_code, target_course)
                and _matches_division(r.division_id, target_div, divisions_by_id)
                and _matches_session_type(r, rule.get("session_type"))
            ]
            if mode == "no_consecutive":
                # For each (division, course, day, p): cannot occupy both p and p+1
                slot_vars: dict[tuple[str, str, int], list] = {}
                for req in matching_reqs:
                    for (start_id, occ_ids, _d, room_id) in candidates.get(req.id, []):
                        var = x.get((req.id, start_id, room_id))
                        if var is not None:
                            for sid in occ_ids:
                                slot_vars.setdefault((req.division_id, req.course_code, sid), []).append(var)
                div_course_pairs = {(r.division_id, r.course_code) for r in matching_reqs}
                for (div_id, c_code) in div_course_pairs:
                    for day, d_slots in days_map.items():
                        for i in range(len(d_slots) - 1):
                            v_pair = slot_vars.get((div_id, c_code, d_slots[i].id), []) + slot_vars.get((div_id, c_code, d_slots[i + 1].id), [])
                            if len(v_pair) > 1:
                                if is_hard:
                                    model.Add(sum(v_pair) <= 1)
                                    stats["constraints_added"] += 1
                                else:
                                    slack = model.NewIntVar(0, len(v_pair), f"dc_ccon_{idx}_{div_id}_{c_code}_{day}_{i}")
                                    model.Add(sum(v_pair) <= 1 + slack)
                                    soft_bucket.append(weight * slack)
            else:
                # max_per_day / spread_across_days
                day_vars: dict[tuple[str, str, int], list] = {}
                seen_bg = set()
                for req in matching_reqs:
                    if req.batch_group_id:
                        if req.batch_group_id in seen_bg:
                            continue
                        seen_bg.add(req.batch_group_id)
                    for (start_id, _occ, day, room_id) in candidates.get(req.id, []):
                        var = x.get((req.id, start_id, room_id))
                        if var is not None:
                            day_vars.setdefault((req.division_id, req.course_code, day), []).append(var)
                for (div_id, c_code, day), vars_ in day_vars.items():
                    if len(vars_) > limit:
                        if is_hard:
                            model.Add(sum(vars_) <= limit)
                            stats["constraints_added"] += 1
                        else:
                            slack = model.NewIntVar(0, len(vars_), f"dc_cday_{idx}_{div_id}_{c_code}_{day}")
                            model.Add(sum(vars_) <= limit + slack)
                            soft_bucket.append(weight * slack)

        # 5. Pin session rule: ensure at least 1 matching session lands at the target day/period/time/room
        elif rtype == "pin_session_rule":
            target_course = rule.get("course_code")
            target_div = rule.get("division_id")
            target_day = rule.get("day")
            target_period = rule.get("period")
            target_start = _parse_hhmm_minutes(rule.get("start_time"))
            target_room = rule.get("room_id")

            matching_reqs = [
                r for r in requirements
                if not r.is_break
                and _matches_course(r.course_code, target_course)
                and _matches_division(r.division_id, target_div, divisions_by_id)
                and _matches_session_type(r, rule.get("session_type"))
            ]
            # Group by division_id so e.g. "Pin OE on Monday at 8 AM" pins it for each matching division
            by_div: dict[str, list] = {}
            for req in matching_reqs:
                by_div.setdefault(req.division_id, []).append(req)

            for div_id, div_reqs in by_div.items():
                pin_vars = []
                for req in div_reqs:
                    for (start_id, _occ, day, room_id) in candidates.get(req.id, []):
                        if target_day is not None and day != target_day:
                            continue
                        ts = time_slots_by_id.get(start_id)
                        if not ts:
                            continue
                        if target_period is not None and ts.period != target_period:
                            continue
                        if target_start is not None:
                            ts_start = _parse_hhmm_minutes(ts.start)
                            if ts_start != target_start:
                                continue
                        if target_room and room_id.strip().upper() != target_room.strip().upper():
                            continue
                        var = x.get((req.id, start_id, room_id))
                        if var is not None:
                            pin_vars.append(var)
                if pin_vars:
                    if is_hard:
                        model.Add(sum(pin_vars) >= 1)
                        stats["constraints_added"] += 1
                    else:
                        miss = model.NewBoolVar(f"dc_pin_miss_{idx}_{div_id}")
                        model.Add(sum(pin_vars) >= 1).OnlyEnforceIf(miss.Not())
                        model.Add(sum(pin_vars) == 0).OnlyEnforceIf(miss)
                        soft_bucket.append(weight * miss)
                elif is_hard:
                    # Target slot/room impossible for this division -> force infeasible
                    model.AddBoolOr([])
                    stats["constraints_added"] += 1

        if soft_bucket:
            soft_terms_by_key[rule_key] = soft_bucket

    return soft_terms_by_key, stats


def evaluate_dynamic_constraints(
    solution: Solution,
    problem: ProblemInstance,
) -> tuple[dict[str, int], dict[str, tuple[int, float]]]:
    """Audit a Solution against `problem.dynamic_constraints`.

    Returns:
        hard_violations: {label: count}
        soft_violations: {label: (count, weight)}
    """
    raw_rules = getattr(problem, "dynamic_constraints", None) or []
    hard_violations: dict[str, int] = {}
    soft_violations: dict[str, tuple[int, float]] = {}
    if not raw_rules:
        return hard_violations, soft_violations

    requirements = expand_requirements(problem)
    assignments = solution.assignment_by_session()
    time_slots_by_id = {t.id: t for t in problem.time_slots}
    slots_by_day_period = {(t.day, t.period): t for t in problem.time_slots}
    divisions_by_id = problem.division_by_id()

    def _occ_ids(ts, dur: int) -> list[int]:
        out = [ts.id]
        for k in range(1, dur):
            nxt = slots_by_day_period.get((ts.day, ts.period + k))
            if nxt:
                out.append(nxt.id)
        return out

    def _record(rule: dict[str, Any], count: int) -> None:
        if count <= 0:
            return
        label = f"dynamic:{rule['id']}"
        if rule["hardness"] == "hard":
            hard_violations[label] = hard_violations.get(label, 0) + count
        else:
            prev_c, _ = soft_violations.get(label, (0, float(rule["weight"])))
            soft_violations[label] = (prev_c + count, float(rule["weight"]))

    for idx, raw in enumerate(raw_rules):
        rule = normalize_dynamic_rule(raw, idx)
        if not rule["enabled"]:
            continue
        rtype = rule["rule_type"]

        if rtype in ("faculty_time_rule", "course_time_rule", "division_time_rule", "room_rule"):
            window_slots = matching_slot_ids_for_rule(problem, rule)
            v_count = 0
            for req in requirements:
                asgn = assignments.get(req.id)
                if not asgn:
                    continue
                ts = time_slots_by_id.get(asgn.time_slot_id)
                if not ts:
                    continue
                occ = _occ_ids(ts, req.duration_slots)
                if candidate_violates_single_rule(req, occ, asgn.room_id, problem, rule, window_slots):
                    v_count += 1
            _record(rule, v_count)

        elif rtype == "faculty_load_rule":
            metric = (rule.get("metric") or "max_daily_hours").lower()
            target_fid = rule.get("faculty_id")
            val = int(rule.get("value") or 4)
            fac_day_hrs: dict[tuple[str, int], int] = {}
            fac_day_periods: dict[tuple[str, int], list[int]] = {}
            for req in requirements:
                if req.is_break or not _matches_faculty(req.faculty_id, target_fid):
                    continue
                asgn = assignments.get(req.id)
                if not asgn:
                    continue
                ts = time_slots_by_id.get(asgn.time_slot_id)
                if not ts:
                    continue
                fac_day_hrs[(req.faculty_id, ts.day)] = fac_day_hrs.get((req.faculty_id, ts.day), 0) + req.duration_slots
                fac_day_periods.setdefault((req.faculty_id, ts.day), []).extend(range(ts.period, ts.period + req.duration_slots))

            v_count = 0
            if metric == "max_daily_hours":
                target_days = set(rule["days"]) if rule["days"] else None
                for (fid, day), hrs in fac_day_hrs.items():
                    if target_days is not None and day not in target_days:
                        continue
                    if hrs > val:
                        v_count += (hrs - val)
            elif metric == "max_consecutive":
                target_days = set(rule["days"]) if rule["days"] else None
                for (fid, day), periods in fac_day_periods.items():
                    if target_days is not None and day not in target_days:
                        continue
                    ps = sorted(set(periods))
                    run = 1
                    for i in range(1, len(ps)):
                        if ps[i] == ps[i - 1] + 1:
                            run += 1
                            if run > val:
                                v_count += 1
                        else:
                            run = 1
            elif metric == "min_free_days":
                worked_by_fid: dict[str, set[int]] = {}
                for (fid, day), hrs in fac_day_hrs.items():
                    if hrs > 0:
                        worked_by_fid.setdefault(fid, set()).add(day)
                max_work_days = max(0, problem.days_per_week - val)
                for fid, days_worked in worked_by_fid.items():
                    if len(days_worked) > max_work_days:
                        v_count += len(days_worked) - max_work_days
            _record(rule, v_count)

        elif rtype == "course_pairing_rule":
            codes = rule.get("course_codes") or []
            mode = rule.get("mode", "no_overlap")
            target_div = rule.get("division_id")
            v_count = 0
            if len(codes) >= 2:
                matching_reqs = [
                    r for r in requirements
                    if not r.is_break
                    and _matches_division(r.division_id, target_div, divisions_by_id)
                    and any(_matches_course(r.course_code, c) for c in codes)
                    and _matches_session_type(r, rule.get("session_type"))
                ]
                if mode == "no_overlap":
                    slot_occ: dict[int, int] = {}
                    for req in matching_reqs:
                        asgn = assignments.get(req.id)
                        if not asgn:
                            continue
                        ts = time_slots_by_id.get(asgn.time_slot_id)
                        if not ts:
                            continue
                        for sid in _occ_ids(ts, req.duration_slots):
                            slot_occ[sid] = slot_occ.get(sid, 0) + 1
                    v_count = sum(max(0, c - 1) for c in slot_occ.values())
                elif mode == "different_days":
                    day_occ: dict[int, int] = {}
                    seen_bg: set[str] = set()
                    for req in matching_reqs:
                        if req.batch_group_id:
                            if req.batch_group_id in seen_bg:
                                continue
                            seen_bg.add(req.batch_group_id)
                        asgn = assignments.get(req.id)
                        if not asgn:
                            continue
                        ts = time_slots_by_id.get(asgn.time_slot_id)
                        if ts:
                            day_occ[ts.day] = day_occ.get(ts.day, 0) + 1
                    v_count = sum(max(0, c - 1) for c in day_occ.values())
                elif mode == "concurrent":
                    by_course: dict[str, list[SessionRequirement]] = {}
                    for req in matching_reqs:
                        for c in codes:
                            if _matches_course(req.course_code, c):
                                by_course.setdefault(c.upper(), []).append(req)
                                break
                    lists = [by_course[c.upper()] for c in codes if c.upper() in by_course]
                    if len(lists) >= 2:
                        base = lists[0]
                        for other in lists[1:]:
                            for k in range(min(len(base), len(other))):
                                a1 = assignments.get(base[k].id)
                                a2 = assignments.get(other[k].id)
                                if a1 and a2 and a1.time_slot_id != a2.time_slot_id:
                                    v_count += 1
            _record(rule, v_count)

        elif rtype == "course_daily_rule":
            target_course = rule.get("course_code")
            target_div = rule.get("division_id")
            mode = rule.get("mode", "no_consecutive")
            limit = int(rule.get("value") or 1)
            matching_reqs = [
                r for r in requirements
                if not r.is_break
                and _matches_course(r.course_code, target_course)
                and _matches_division(r.division_id, target_div, divisions_by_id)
                and _matches_session_type(r, rule.get("session_type"))
            ]
            v_count = 0
            if mode == "no_consecutive":
                dc_day_periods: dict[tuple[str, str, int], list[int]] = {}
                for req in matching_reqs:
                    asgn = assignments.get(req.id)
                    if not asgn:
                        continue
                    ts = time_slots_by_id.get(asgn.time_slot_id)
                    if ts:
                        dc_day_periods.setdefault((req.division_id, req.course_code, ts.day), []).extend(
                            range(ts.period, ts.period + req.duration_slots)
                        )
                for ps in dc_day_periods.values():
                    ps = sorted(set(ps))
                    for i in range(1, len(ps)):
                        if ps[i] == ps[i - 1] + 1:
                            v_count += 1
            else:
                dc_day_cnt: dict[tuple[str, str, int], int] = {}
                seen_bg = set()
                for req in matching_reqs:
                    if req.batch_group_id:
                        if req.batch_group_id in seen_bg:
                            continue
                        seen_bg.add(req.batch_group_id)
                    asgn = assignments.get(req.id)
                    if not asgn:
                        continue
                    ts = time_slots_by_id.get(asgn.time_slot_id)
                    if ts:
                        key = (req.division_id, req.course_code, ts.day)
                        dc_day_cnt[key] = dc_day_cnt.get(key, 0) + 1
                for cnt in dc_day_cnt.values():
                    if cnt > limit:
                        v_count += cnt - limit
            _record(rule, v_count)

        elif rtype == "pin_session_rule":
            target_course = rule.get("course_code")
            target_div = rule.get("division_id")
            target_day = rule.get("day")
            target_period = rule.get("period")
            target_start = _parse_hhmm_minutes(rule.get("start_time"))
            target_room = rule.get("room_id")

            matching_reqs = [
                r for r in requirements
                if not r.is_break
                and _matches_course(r.course_code, target_course)
                and _matches_division(r.division_id, target_div, divisions_by_id)
                and _matches_session_type(r, rule.get("session_type"))
            ]
            by_div: dict[str, list[SessionRequirement]] = {}
            for req in matching_reqs:
                by_div.setdefault(req.division_id, []).append(req)
            v_count = 0
            for div_id, div_reqs in by_div.items():
                matched = False
                for req in div_reqs:
                    asgn = assignments.get(req.id)
                    if not asgn:
                        continue
                    ts = time_slots_by_id.get(asgn.time_slot_id)
                    if not ts:
                        continue
                    if target_day is not None and ts.day != target_day:
                        continue
                    if target_period is not None and ts.period != target_period:
                        continue
                    if target_start is not None and _parse_hhmm_minutes(ts.start) != target_start:
                        continue
                    if target_room and asgn.room_id.strip().upper() != target_room.strip().upper():
                        continue
                    matched = True
                    break
                if not matched:
                    v_count += 1
            _record(rule, v_count)

    return hard_violations, soft_violations
