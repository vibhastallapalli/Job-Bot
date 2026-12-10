"""
Per-job resume tailoring.

The model is only ever allowed to REORDER and SELECT: it returns indices into
the existing resume and skill strings copied from it. It never writes prose.
That is enforced, not merely requested — _apply() rejects any index it didn't
hand out and any skill string that isn't already in the resume.

Two properties fall out of that constraint:
  - Nothing can be fabricated. Every word in the output came from resume.json.
  - The output is never longer than the base resume, so a one-page base stays
    one page. (The compiler's page guard still backstops it.)

    from modules.resume.resume_tailor import tailor
    tailored = tailor(resume, job, config)
"""

import os

from modules.ai.ai_client import AIError, chat_json
from modules.resume.resume_compiler import ResumeCompiler, load_resume

# Job descriptions are long and mostly boilerplate; this bounds per-job cost.
# Explicit rather than silent — raise it if postings get cut off mid-requirement.
MAX_DESC_CHARS = 8000


def tailor(resume: dict, job: dict, config: dict, usage: dict | None = None) -> dict:
    """Return a reordered/filtered copy of `resume` aimed at `job`."""
    plan = chat_json(_prompt(resume, job), config, tier="mid", usage=usage)
    return _apply(resume, plan)


def build_for_job(config: dict, job: dict, db_conn=None) -> str | None:
    """
    Return the path to a resume PDF for `job`, tailored if possible.

    Always degrades rather than failing the application: if tailoring is off,
    errors, or produces something that won't compile, the untailored base
    resume is used instead. Returns None only if even the base won't build.

    Results are cached per job id, so re-running an application does not spend
    tokens again.
    """
    resume_cfg = config.get("resume", {})
    compiler = ResumeCompiler(resume_cfg)
    name = f"resume_job_{job['id']}"

    cached = os.path.join(compiler.output_dir, f"{name}.pdf")
    if os.path.exists(cached):
        return cached

    base = load_resume(resume_cfg.get("data"))
    data, label = base, "base"

    legacy = config.get("openrouter", {})
    if config.get("llm", {}).get("tailor_resume", legacy.get("tailor_resume", False)):
        usage: dict = {}
        try:
            data = tailor(base, job, config, usage=usage)
            label = "tailored"
        except (AIError, KeyError, ValueError) as exc:
            _log(db_conn, "WARNING", f"Tailoring failed for job {job['id']}, using base resume: {exc}")
        if usage:
            cost = f", cost ${usage['cost']}" if "cost" in usage else ""
            _log(
                db_conn, "INFO",
                f"Tailor usage job {job['id']}: {usage['model']} "
                f"{usage['prompt_tokens']} in + {usage['completion_tokens']} out "
                f"= {usage['total_tokens']} tokens{cost}",
            )

    try:
        path = compiler.compile(data, name=name)
        _log(db_conn, "INFO", f"Built {label} resume for {job.get('title', 'job')} at {job.get('company', '?')}")
        return path
    except Exception as exc:
        if label == "base":
            _log(db_conn, "ERROR", f"Resume compile failed for job {job['id']}: {exc}")
            return None
        # Tailored version wouldn't build — fall back rather than apply with none.
        _log(db_conn, "WARNING", f"Tailored resume failed to compile ({exc}); falling back to base")
        try:
            return compiler.compile(base, name=name)
        except Exception as exc2:
            _log(db_conn, "ERROR", f"Base resume compile failed for job {job['id']}: {exc2}")
            return None


def _log(db_conn, level: str, message: str) -> None:
    if db_conn is None:
        return
    try:
        db_conn.execute(
            "INSERT INTO logs (level, module, message) VALUES (?, 'resume', ?)",
            (level, message),
        )
        db_conn.commit()
    except Exception:
        pass   # logging must never break an application run


def _prompt(resume: dict, job: dict) -> str:
    exp = "\n".join(
        f"  {i}: {e['org']} — {e['role']} ({e['tech']})"
        for i, e in enumerate(resume["experience"])
    )
    proj = "\n".join(
        f"  {i}: {p['name']} ({p['tech']})"
        for i, p in enumerate(resume["projects"])
    )
    skills = "\n".join(f"  {c}: {v}" for c, v in resume["skills"].items())
    desc = (job.get("description") or "")[:MAX_DESC_CHARS]

    return f"""\
You are tailoring a one-page resume for a specific job by REORDERING and SELECTING
existing content. You must not write, rewrite, or invent any text.

JOB: {job.get('title', '')} at {job.get('company', '')}
DESCRIPTION:
{desc}

EXPERIENCE (index: content)
{exp}

PROJECTS (index: content)
{proj}

SKILLS (category: comma-separated items)
{skills}

Return ONLY this JSON object:
{{
  "experience": [indices, most relevant first],
  "projects": [indices, most relevant first],
  "skills": {{"<category>": ["items reordered, most relevant first"]}}
}}

Rules:
- Use only the indices shown above. Keep every experience entry.
- You may drop at most 1 project if it is clearly irrelevant to this job.
- Skill items must be copied EXACTLY as written. You may reorder and you may
  drop items, but never reword, merge, expand, or add one.
- Keep every skill category, even if you reorder inside it.
- Output the JSON object and nothing else."""


def _apply(resume: dict, plan: dict) -> dict:
    """Validate the model's plan against the resume and apply it."""
    out = dict(resume)

    out["experience"] = _pick(resume["experience"], plan.get("experience"), "experience")
    out["projects"] = _pick(resume["projects"], plan.get("projects"), "projects")

    skills_plan = plan.get("skills") or {}
    if not isinstance(skills_plan, dict):
        raise AIError("skills must be an object of category -> list")

    new_skills = {}
    for category, original in resume["skills"].items():
        allowed = [s.strip() for s in original.split(",") if s.strip()]
        chosen = skills_plan.get(category)
        if not chosen:
            new_skills[category] = original      # category untouched by the model
            continue
        if not isinstance(chosen, list):
            raise AIError(f"skills[{category!r}] must be a list")
        unknown = [s for s in chosen if s not in allowed]
        if unknown:
            raise AIError(f"skills[{category!r}] invented items: {unknown}")
        if len(set(chosen)) != len(chosen):
            raise AIError(f"skills[{category!r}] has duplicates")
        new_skills[category] = ", ".join(chosen)
    out["skills"] = new_skills

    return out


def _pick(items: list, order, label: str) -> list:
    """Return `items` reordered by `order`, rejecting anything out of range."""
    if order is None:
        return items
    if not isinstance(order, list) or not order:
        raise AIError(f"{label} order must be a non-empty list")
    if len(set(order)) != len(order):
        raise AIError(f"{label} order has duplicate indices: {order}")
    for i in order:
        if not isinstance(i, int) or not 0 <= i < len(items):
            raise AIError(f"{label} order has invalid index {i!r}")
    return [items[i] for i in order]


if __name__ == "__main__":
    base = {
        "experience": [{"org": "A", "role": "r", "tech": "t"},
                       {"org": "B", "role": "r", "tech": "t"}],
        "projects": [{"name": "P0", "tech": "t"}, {"name": "P1", "tech": "t"},
                     {"name": "P2", "tech": "t"}],
        "skills": {"Software": "Python, C++, SQL", "Other": "CAD, FEA"},
    }

    # Reorder + drop one project, reorder skills, leave a category alone.
    got = _apply(base, {"experience": [1, 0], "projects": [2, 0],
                        "skills": {"Software": ["SQL", "Python"]}})
    assert [e["org"] for e in got["experience"]] == ["B", "A"]
    assert [p["name"] for p in got["projects"]] == ["P2", "P0"]
    assert got["skills"]["Software"] == "SQL, Python"
    assert got["skills"]["Other"] == "CAD, FEA"      # untouched category survives
    assert base["projects"][0]["name"] == "P0"       # base not mutated

    def rejects(plan, why):
        try:
            _apply(base, plan)
        except AIError:
            return
        raise SystemExit(f"should have rejected: {why}")

    rejects({"projects": [0, 9]}, "index out of range")
    rejects({"projects": [0, 0]}, "duplicate index")
    rejects({"projects": "all"}, "non-list order")
    rejects({"skills": {"Software": ["Rust"]}}, "invented skill")
    rejects({"skills": {"Software": ["Python", "Python"]}}, "duplicate skill")
    rejects({"skills": ["Python"]}, "skills not an object")
    print("resume_tailor OK")
