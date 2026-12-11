"""Tests for AI-parsed dynamic timetable constraints across engine, scorer, CP-SAT, and API."""
from __future__ import annotations

import copy
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from engine.dynamic_constraints import evaluate_dynamic_constraints, normalize_dynamic_rule
from engine.io_json import problem_from_dict, problem_to_dict
from engine.llm_constraints import (
    check_constraints_feasibility,
    get_ai_provider_status,
    parse_constraints_with_ai,
)
from engine.models import Assignment, Solution, expand_requirements
from engine.scoring import score
from engine.solvers.cpsat import CPSATSolver
from webapp.db import init_db, set_engine
from webapp.models_db import (
    Allocation,
    Branch,
    Course,
    Division,
    DynamicConstraint,
    Faculty,
    Room,
    SlotTemplate,
)
from webapp.problem_builder import build_problem_dict
from webapp.server import app


def test_problem_json_roundtrip_with_dynamic_constraints(small_problem):
    p = copy.copy(small_problem)
    p.dynamic_constraints = [
        normalize_dynamic_rule({
            "id": "dc_test",
            "raw_text": "No classes on Friday",
            "rule_type": "division_time_rule",
            "division_id": "ALL",
            "days": [4],
            "mode": "forbid",
            "hardness": "soft",
            "weight": 150.0,
        })
    ]
    d = problem_to_dict(p)
    assert "dynamic_constraints" in d
    p2 = problem_from_dict(d)
    assert len(p2.dynamic_constraints) == 1
    assert p2.dynamic_constraints[0]["id"] == "dc_test"


def test_cpsat_enforces_hard_faculty_time_rule_and_scorer_audits(small_problem):
    p = copy.copy(small_problem)
    reqs = [r for r in expand_requirements(p) if r.faculty_id and not r.is_break]
    target_fid = reqs[0].faculty_id

    # Forbid target faculty on Friday afternoon (>= 14:00)
    p.dynamic_constraints = [
        normalize_dynamic_rule({
            "id": "dc_fac_fri",
            "raw_text": f"Faculty {target_fid} unavailable on Friday after 14:00",
            "rule_type": "faculty_time_rule",
            "faculty_id": target_fid,
            "mode": "forbid",
            "days": [4],
            "start_time": "14:00",
            "end_time": "23:59",
            "hardness": "hard",
        })
    ]

    sol = CPSATSolver().solve(p, time_limit_s=15.0)
    assert sol.status in ("OPTIMAL", "FEASIBLE")
    sc = score(sol, p)
    assert sc.hard_violations == 0

    slots_by_id = {t.id: t for t in p.time_slots}
    req_by_id = {r.id: r for r in expand_requirements(p)}
    for a in sol.assignments:
        req = req_by_id[a.session_id]
        if req.faculty_id == target_fid:
            ts = slots_by_id[a.time_slot_id]
            assert not (ts.day == 4 and ts.start >= "14:00")

    # Construct a violating assignment and verify scorer flags it
    bad_sol = copy.deepcopy(sol)
    fri_pm_slot = next(t.id for t in p.time_slots if t.day == 4 and t.start >= "14:00")
    for i, a in enumerate(bad_sol.assignments):
        if req_by_id[a.session_id].faculty_id == target_fid and req_by_id[a.session_id].duration_slots == 1:
            bad_sol.assignments[i] = Assignment(session_id=a.session_id, time_slot_id=fri_pm_slot, room_id=a.room_id)
            break
    hard_v, _ = evaluate_dynamic_constraints(bad_sol, p)
    assert hard_v.get("dynamic:dc_fac_fri", 0) >= 1


def test_cpsat_enforces_course_time_and_room_rules(small_problem):
    p = copy.copy(small_problem)
    reqs = [r for r in expand_requirements(p) if not r.is_break and r.duration_slots == 1]
    target_course = reqs[0].course_code
    lab_room = next((r.id for r in p.rooms if r.room_type == "lab"), None)

    rules = [
        normalize_dynamic_rule({
            "id": "dc_course_morning",
            "raw_text": f"Schedule {target_course} theory before 13:00",
            "rule_type": "course_time_rule",
            "course_code": target_course,
            "session_type": "Theory",
            "mode": "require_only",
            "start_time": "00:00",
            "end_time": "13:00",
            "hardness": "hard",
        }),
    ]
    if lab_room:
        rules.append(normalize_dynamic_rule({
            "id": "dc_room_maint",
            "raw_text": f"Room {lab_room} unavailable on Monday morning",
            "rule_type": "room_rule",
            "room_id": lab_room,
            "mode": "forbid_room_slots",
            "days": [0],
            "start_time": "08:00",
            "end_time": "12:00",
            "hardness": "soft",
            "weight": 300.0,
        }))

    p.dynamic_constraints = rules
    sol = CPSATSolver().solve(p, time_limit_s=15.0)
    assert sol.status in ("OPTIMAL", "FEASIBLE")
    sc = score(sol, p)
    assert sc.hard_violations == 0

    slots_by_id = {t.id: t for t in p.time_slots}
    req_by_id = {r.id: r for r in expand_requirements(p)}
    for a in sol.assignments:
        req = req_by_id[a.session_id]
        if req.course_code == target_course and req.session_type.value == "Theory":
            assert slots_by_id[a.time_slot_id].end <= "13:00"


def test_local_nlp_parses_multiple_constraints_from_textarea(small_problem):
    fac = small_problem.faculty[0]
    course = next(c for c in small_problem.courses if c.theory_sessions_per_week > 0)
    room = small_problem.rooms[0]

    text = (
        f"1. Prof. {fac.id} should not have any classes on Friday after 2 PM\n"
        f"2. Schedule {course.code} theory lectures before 12 PM\n"
        f"3. Prefer {room.id} unavailable on Wednesday morning"
    )
    res = parse_constraints_with_ai(
        text,
        problem=small_problem,
        provider="local_nlp",
        check_feasibility=True,
    )
    assert res["parser_mode"] == "local_nlp"
    rules = res["constraints"]
    assert len(rules) == 3

    assert rules[0]["rule_type"] == "faculty_time_rule"
    assert rules[0]["faculty_id"] == fac.id
    assert rules[0]["days"] == [4]
    assert rules[0]["start_time"] == "14:00"
    assert rules[0]["hardness"] == "hard"

    assert rules[1]["rule_type"] == "course_time_rule"
    assert rules[1]["course_code"] == course.code
    assert rules[1]["mode"] == "require_only"
    assert rules[1]["end_time"] == "12:00"

    assert rules[2]["rule_type"] == "room_rule"
    assert rules[2]["room_id"] == room.id
    assert rules[2]["days"] == [2]
    assert rules[2]["hardness"] == "soft"

    assert res["feasibility"] is not None
    assert res["feasibility"]["valid"] is True


def test_ai_provider_mocked_gemini_grounding(small_problem, monkeypatch):
    fac = small_problem.faculty[0]
    course = small_problem.courses[0]

    fake_payload = {
        "constraints": [
            {
                "raw_text": f"{fac.name} unavailable Monday morning",
                "summary": f"{fac.id} has no sessions on Monday 08:00-12:00",
                "rule_type": "faculty_time_rule",
                "hardness": "hard",
                "faculty_id": fac.name,  # test grounding from name -> id
                "mode": "forbid",
                "days": [0],
                "start_time": "08:00",
                "end_time": "12:00",
            },
            {
                "raw_text": f"Prefer {course.title} before 1 PM",
                "summary": f"Prefer {course.code} before 13:00",
                "rule_type": "course_time_rule",
                "hardness": "soft",
                "course_code": course.title,  # test grounding from title -> code
                "mode": "require_only",
                "start_time": "00:00",
                "end_time": "13:00",
            },
        ],
        "warnings": [],
    }

    monkeypatch.setattr(
        "engine.llm_constraints._call_gemini",
        lambda prompt, key: (fake_payload, "gemini-2.5-flash"),
    )

    res = parse_constraints_with_ai(
        f"{fac.name} unavailable Monday morning. Prefer {course.title} before 1 PM.",
        problem=small_problem,
        provider="gemini",
        api_key="fake-test-key",
        check_feasibility=False,
    )
    assert res["parser_mode"] == "gemini"
    assert res["model"] == "gemini-2.5-flash"
    assert len(res["constraints"]) == 2
    assert res["constraints"][0]["faculty_id"] == fac.id
    assert res["constraints"][1]["course_code"] == course.code
    assert res["constraints"][1]["hardness"] == "soft"


def test_feasibility_check_detects_impossible_hard_constraint(small_problem):
    fac = small_problem.faculty[0]
    # Forbid faculty on ALL 5 weekdays -> 0 candidate slots for their assigned course
    impossible_rule = normalize_dynamic_rule({
        "raw_text": f"Faculty {fac.id} unavailable Monday to Friday",
        "rule_type": "faculty_time_rule",
        "faculty_id": fac.id,
        "mode": "forbid",
        "days": [0, 1, 2, 3, 4],
        "hardness": "hard",
    })
    feas = check_constraints_feasibility([impossible_rule], small_problem)
    assert feas["feasible"] is False
    assert feas["feasibility_score"] == 0
    assert len(feas["conflicts"]) >= 1


@pytest.fixture
def api_client(tmp_path):
    db_file = tmp_path / "test_dyn.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    set_engine(engine)
    init_db()

    with Session(engine) as s:
        branch = Branch(code="CSE-TEST", name="CSE Test", year_label="SY", semester=4)
        s.add(branch)
        s.commit()
        s.refresh(branch)

        fac = Faculty(code="NM", name="Dr. Nilesh Marathe", max_load_hours_per_week=20, max_consecutive_sessions=3)
        s.add(fac)
        s.add(Room(code="CR51", name="Classroom 51", capacity=70, room_type="classroom"))
        s.add(Room(code="L1", name="Lab 1", capacity=40, room_type="lab"))
        s.add(Room(code="L2", name="Lab 2", capacity=40, room_type="lab"))

        for d in range(5):
            for p in range(8):
                s.add(SlotTemplate(day=d, period=p, start=f"{8 + p:02d}:00", end=f"{9 + p:02d}:00"))

        c1 = Course(branch_id=branch.id, code="DS", title="Data Structures", credits=3, category="Major", theory_per_week=3, practical_per_week=2)
        c2 = Course(branch_id=branch.id, code="ML", title="Machine Learning", credits=3, category="Major", theory_per_week=3, practical_per_week=0)
        s.add_all([c1, c2])
        s.commit()
        s.refresh(c1)
        s.refresh(c2)
        s.refresh(fac)

        div = Division(branch_id=branch.id, name="D1", program="FYUP", semester=4, student_count=60)
        s.add(div)
        s.commit()
        s.refresh(div)

        s.add(Allocation(division_id=div.id, course_id=c1.id, faculty_id=fac.id, batch1_faculty_id=fac.id, batch2_faculty_id=fac.id))
        s.add(Allocation(division_id=div.id, course_id=c2.id, faculty_id=fac.id))
        s.commit()

    with TestClient(app) as c:
        c.post("/api/auth/bootstrap", json={"faculty_code": "NM", "email": "nm@djsce.edu.in", "password": "Password123!"})
        yield c, engine

    engine.dispose()


def test_dynamic_constraints_api_crud_and_problem_builder(api_client):
    client, engine = api_client

    r_status = client.get("/api/constraints/dynamic/status")
    assert r_status.status_code == 200
    assert "provider" in r_status.json()

    # 1. Parse multi-line text preview
    text = (
        "1. Prof. NM unavailable on Friday after 2 PM\n"
        "2. Schedule DS theory lectures before 12 PM\n"
        "3. Prefer Lab L2 unavailable on Wednesday morning"
    )
    r_parse = client.post("/api/constraints/dynamic/parse", json={"text": text, "check_feasibility": False})
    assert r_parse.status_code == 200, r_parse.text
    parsed = r_parse.json()
    assert len(parsed["constraints"]) == 3

    # 2. Save directly from text
    r_save = client.post("/api/constraints/dynamic", json={"text": text})
    assert r_save.status_code == 200, r_save.text
    saved = r_save.json()["saved"]
    assert len(saved) == 3

    # 3. List saved constraints
    r_list = client.get("/api/constraints/dynamic")
    assert r_list.status_code == 200
    rows = r_list.json()
    assert len(rows) == 3

    # 4. Problem builder includes all 3 enabled constraints
    with Session(engine) as s:
        pdict = build_problem_dict(s)
        assert len(pdict.get("dynamic_constraints", [])) == 3

    # 5. Disable first rule & flip second rule to soft
    first_id = rows[0]["id"]
    second_id = rows[1]["id"]
    assert client.put(f"/api/constraints/dynamic/{first_id}", json={"enabled": False}).status_code == 200
    r_flip = client.put(f"/api/constraints/dynamic/{second_id}", json={"hardness": "soft"})
    assert r_flip.status_code == 200
    assert r_flip.json()["hardness"] == "soft"

    with Session(engine) as s:
        pdict = build_problem_dict(s)
        assert len(pdict.get("dynamic_constraints", [])) == 2

    # 6. Delete single rule and clear all
    assert client.delete(f"/api/constraints/dynamic/{first_id}").status_code == 200
    assert len(client.get("/api/constraints/dynamic").json()) == 2
    assert client.delete("/api/constraints/dynamic").status_code == 200
    assert len(client.get("/api/constraints/dynamic").json()) == 0

    # 7. Platform HTML contains the new textarea and AI dynamic constraints UI
    r_plat = client.get("/platform")
    assert r_plat.status_code == 200
    assert "dcTextarea" in r_plat.text
    assert "dcDropZone" in r_plat.text
    assert "solverQuickConstraintsInput" in r_plat.text


def _make_sample_docx_bytes(paragraphs: list[str]) -> bytes:
    import io
    import zipfile
    from xml.sax.saxutils import escape

    buf = io.BytesIO()
    p_xml = "".join(f"<w:p><w:r><w:t>{escape(p)}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def test_file_upload_docx_xlsx_csv_and_txt(api_client):
    import io
    import openpyxl

    client, _engine = api_client

    # 1. Word .docx upload -> parse-file
    docx_bytes = _make_sample_docx_bytes([
        "Timetable Constraints",
        "1. Prof. NM should not have any classes on Friday after 2 PM",
        "2. Schedule DS theory lectures before 12 PM",
    ])
    r_docx = client.post(
        "/api/constraints/dynamic/parse-file",
        files={"file": ("constraints.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"check_feasibility": "false"},
    )
    assert r_docx.status_code == 200, r_docx.text
    j_docx = r_docx.json()
    assert j_docx["file_type"] == "docx"
    assert len(j_docx["constraints"]) == 2
    assert j_docx["constraints"][0]["faculty_id"] == "NM"
    assert j_docx["constraints"][1]["course_code"] == "DS"

    # 2. Excel .xlsx upload -> upload & save
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Rule", "Details"])
    ws.append(["1", "Prefer Lab L2 unavailable on Wednesday morning"])
    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    r_xlsx = client.post(
        "/api/constraints/dynamic/upload",
        files={"file": ("rules.xlsx", xlsx_buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_xlsx.status_code == 200, r_xlsx.text
    j_xlsx = r_xlsx.json()
    assert j_xlsx["file_type"] == "xlsx"
    assert len(j_xlsx["saved"]) == 1
    assert j_xlsx["saved"][0]["rule_json"]["room_id"] == "L2"

    # 3. Plain text / CSV upload -> parse-file
    csv_bytes = b"Prof. NM unavailable Monday before 10 AM\n"
    r_csv = client.post(
        "/api/constraints/dynamic/parse-file",
        files={"file": ("rules.csv", csv_bytes, "text/csv")},
        data={"check_feasibility": "false"},
    )
    assert r_csv.status_code == 200, r_csv.text
    assert r_csv.json()["file_type"] == "csv"
    assert len(r_csv.json()["constraints"]) == 1
