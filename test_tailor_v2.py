"""Offline resume and fit checks. Run: python test_tailor_v2.py."""

from test_support import assert_test_db

assert_test_db()

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pypdf import PdfWriter

from database import database_db
from modules.ai.ai_client import AIError
from modules.match import fit
from modules.resume import resume_tailor as tailor

BASE = {
    "name": "Sample Candidate", "contact": [{"text": "sample@example.invalid", "url": ""}],
    "education": [{"school": "Sample College"}],
    "experience": [
        {"org": "Museum", "tech": "SQL", "bullets": ["Updated SQL records", "Filed catalog entries"],
         "extra_bullets": ["Queried exhibit data with SQL"]},
        {"org": "Library", "tech": "Python", "bullets": ["Built a Python index", "Maintained records"]},
    ],
    "projects": [
        {"name": "Catalog", "tech": "Python", "bullets": [
            "Created a Python index covering 250 separate records in the catalog", "Wrote a manual"],
         "bullet_variants": [
             {"source": "concise", "text": "Indexed 250 records with Python"},
             {"source": "alternate", "text": "Built a catalog index for 250 records in Python"},
         ]},
    ],
    "extra_projects": [
        {"name": "Map", "tech": "QGIS", "bullets": ["Mapped wells", "Checked coordinates"]},
    ],
    "skills": {"Tools": "SQL, Python"},
    "extra_skills": {"Mapping": "QGIS", "Tools": "SQLite"},
    "_notes": "extraterrestrial",
}
PLAN = {
    "experience": [{"id": "exp1", "bullets": ["exp1.b1", "exp1.b0"]},
                   {"id": "exp0", "bullets": ["exp0.x0", "exp0.b1"]}],
    "projects": [{"id": "proj0", "bullets": ["proj0.b0", "proj0.b1"]}],
    "skills": {"skill:Mapping": ["QGIS"], "skill:Tools": ["SQLite", "Python", "SQL"]},
}
JOB = {"id": 1, "title": "Data Intern", "description": "Python SQL Python SQL"}
GOOD = {"score": 91, "reasons": ["SQL and Python"], "role_family": "data"}


def check_plans():
    catalog = tailor._catalog(BASE)
    for bad in ({"education": []}, {"skills": {"skill:Tools": ["Invented language"]}},
                {"skills": {"skill:Mapping": ["QGIS"], "skill:Tools": ["SQLite", "Python"]}},
                {"experience": PLAN["experience"][:1]}, {"projects": [{"id": "unknown", "bullets": []}]},
                *({"projects": [{"id": "proj0", "bullets": ids}]} for ids in (
                    ["proj0.b0", "proj0.v0"], ["proj0.v0", "proj0.v1"],
                    ["proj0.b0", "exp0.b1"], ["proj0.b0", "proj0.b99"],
                    ["proj0.b0", "Invented project bullet"], ["proj0.b0", {}]))):
        try:
            tailor._validate({**PLAN, **bad}, catalog)
        except AIError:
            pass
        else:
            raise AssertionError(bad)
    with patch.object(tailor, "chat_json", return_value=PLAN) as chat:
        out = tailor.tailor(BASE, JOB, {})
        assert chat.call_args.kwargs["tier"] == "cheap"
        tailor.tailor(BASE, {**JOB, "fit_score": 91}, {"llm": {"sonnet_for_top": True}})
        assert chat.call_args.kwargs["tier"] == "mid"
    assert out["experience"] == [
        dict(BASE["experience"][1], bullets=["Maintained records", "Built a Python index"]),
        dict(BASE["experience"][0], bullets=["Queried exhibit data with SQL", "Filed catalog entries"]),
    ]
    assert out["projects"] == BASE["projects"]
    assert out["education"] == BASE["education"]
    assert list(out["skills"].items()) == [("Mapping", "QGIS"), ("Tools", "SQLite, Python, SQL")]
    with patch("modules.ai.ai_client.requests.post") as post:
        fallback = tailor.tailor(BASE, JOB, {})
        post.assert_not_called()
    with patch.object(tailor, "chat_json", return_value={"experience": "garbage"}):
        assert tailor.tailor(BASE, JOB, {}) == fallback
    assert fallback["experience"][0]["bullets"][0] == "Queried exhibit data with SQL"
    assert "extraterrestrial" not in fit.vocabulary(BASE)
    print("  ok  strict IDs, fact groups, exact application, cheap/mid tiers and deterministic fallback")


def check_sparse_skills():
    resume = {"skills": {"Languages": "SQL, Python", "Tools": "Git"}}
    catalog = tailor._catalog(resume)
    plan = tailor._fallback(resume, catalog, {})
    tailor._validate(plan, catalog)
    assert tailor._apply(resume, plan, catalog)["skills"] == resume["skills"]
    print("  ok  sparse resume keeps its available skills and can pass validation")


def check_db(directory):
    db_path = str(Path(directory) / "test.db")
    with patch.object(database_db, "DB_PATH", db_path), closing(sqlite3.connect(db_path)) as db:
        db.executescript("""
            CREATE TABLE jobs (id INTEGER PRIMARY KEY, url TEXT, title TEXT, status TEXT DEFAULT 'discovered');
            CREATE TABLE daily_stats (attempts INTEGER);
        """)
        for _ in range(2):
            database_db.migrate_db()
        database_db.init_db()
        for i in range(1, 5):
            db.execute("INSERT INTO jobs(id,url) VALUES (?,?)", (i, f"https://example.invalid/{i}"))
        db.commit()
        with patch.object(fit, "chat_json") as chat, patch.object(tailor, "chat_json") as tailor_chat:
            low = fit.score_job({}, {**JOB, "title": "Geologist", "description": "Sediment shale strata"}, BASE, db)
            assert low["kw_score"] == 0 and low["fit_score"] is None
            assert db.execute("SELECT status FROM jobs WHERE id=1").fetchone() == ("low_fit",)
            tailor.tailor(BASE, low, {})
            chat.assert_not_called()
            tailor_chat.assert_not_called()

        def answer(prompt, config, *, usage, tier, **kwargs):
            assert tier == "cheap"
            usage.update(model="test/cheap", prompt_tokens=10, completion_tokens=3, cost=0.012)
            return GOOD

        with patch.object(fit, "chat_json", side_effect=answer) as chat:
            good_job = {**JOB, "id": 2}
            first = fit.score_job({}, good_job, BASE, db)
            assert first["fit_score"] == 91
            assert first["role_family"] == "data"
            assert json.loads(first["fit_reasons"]) == GOOD["reasons"]
            assert fit.score_job({}, good_job, BASE, db) == first
            chat.assert_called_once()

        with patch.object(fit, "chat_json", return_value={**GOOD, "score": True}):
            offline = fit.score_job({}, {**JOB, "id": 4}, BASE, db)
        assert offline["fit_score"] == offline["kw_score"]
        assert offline["role_family"] == "data" and json.loads(offline["fit_reasons"])

        def select(prompt, config, *, usage, **kwargs):
            usage.update(model="test/cheap", prompt_tokens=20, completion_tokens=5)
            return deepcopy(PLAN)

        for job_id, pages in ((2, [2, 2, 1]), (3, [2, 2, 2, 1])):
            compiled = []

            def compile_pdf(data, output_dir, name, **kwargs):
                compiled.append(deepcopy(data))
                pdf = Path(output_dir) / f"{name}.pdf"
                writer = PdfWriter()
                for _ in range(pages[len(compiled) - 1]):
                    writer.add_blank_page(width=100, height=100)
                writer.write(pdf)
                return str(pdf)

            config = {"llm": {"tailor_resume": True}, "resume": {"output_dir": directory}}
            with (
                patch.object(tailor, "load_resume", return_value=BASE),
                patch.object(tailor, "chat_json", side_effect=select) as chat,
                patch.object(tailor.ResumeCompiler, "compile", side_effect=compile_pdf),
                patch.object(tailor, "_pdf_text", return_value="Sample Candidate sample@example.invalid Python"),
            ):
                target = {**JOB, "id": job_id}
                pdf = tailor.build_for_job(config, target, db)
                assert pdf and Path(pdf).is_file()
                assert tailor.build_for_job(config, target, db) == pdf
                chat.assert_called_once()
            assert len(compiled) == len(pages)
            assert compiled[0]["projects"][0]["bullets"][0] == BASE["projects"][0]["bullets"][0]
            assert compiled[1]["projects"][0]["bullets"] == ["Indexed 250 records with Python", "Wrote a manual"]
            assert compiled[2]["projects"][0]["bullets"] == ["Indexed 250 records with Python"]
            if job_id == 3:
                assert compiled[3] == BASE
            kw, coverage = db.execute("SELECT kw_score,resume_coverage FROM jobs WHERE id=?", (job_id,)).fetchone()
            assert 0 < coverage < kw

        assert db.execute("SELECT job_id,task,model,prompt_tokens,completion_tokens,cost FROM llm_usage "
                          "ORDER BY id").fetchall() == [
            (2, "fit", "test/cheap", 10, 3, 0.012),
            (2, "tailor", "test/cheap", 20, 5, None),
            (3, "tailor", "test/cheap", 20, 5, None),
        ]
    print("  ok  idempotent migration, low-fit gate, fit cache, page guard, PDF cache/coverage and usage")


if __name__ == "__main__":
    check_plans()
    check_sparse_skills()
    with TemporaryDirectory() as tmp:
        check_db(tmp)
    print("tailor v2 OK")

