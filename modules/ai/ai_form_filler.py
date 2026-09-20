"""
Form field answerer.

answer_question() is called when the static config has no answer for a
required form field.  It sends the applicant's profile and the specific
job context to the model and returns a ready-to-paste string.

Goes through modules/ai/ai_client.py (OpenRouter) so the whole project runs
on one key — config.json -> openrouter.api_key — and one model setting.

Field type behaviour:
  select   — the model picks exactly one option from the provided list (verbatim)
  number   — the model returns only a number, no other text
  text / textarea — the model keeps the answer to 3 sentences or fewer
"""

from modules.ai.ai_client import AIError, chat


def answer_question(
    question_label: str,
    field_type: str,
    options: list[str] | None,
    config: dict,
    job: dict,
) -> str:
    """
    Ask the model to answer a single job-application form question.

    Returns the answer string, or "" if the call fails or no key is set.
    """
    applicant = config.get("applicant", {})
    answers   = config.get("answers",   {})

    name       = applicant.get("name",  "the applicant")
    bio        = applicant.get("bio",   "")
    years_exp  = str(answers.get("years_experience", ""))
    job_title  = job.get("title",   "this role")
    company    = job.get("company", "this company")

    if field_type == "select" and options:
        options_block = "\n".join(f"  - {o}" for o in options)
        field_instruction = (
            f"Choose exactly one of the following options and return it verbatim "
            f"with no other text:\n{options_block}"
        )
    elif field_type == "number":
        field_instruction = "Return only a number with no other text or punctuation."
    else:
        field_instruction = "Answer in 3 sentences or fewer. Do not add a greeting or sign-off."

    prompt = f"""\
You are helping {name} fill out a job application for {job_title} at {company}.

Applicant profile:
  Name: {name}
  Years of experience: {years_exp}
  Bio: {bio}

Form question: {question_label}

{field_instruction}

Only answer the question. Do not explain, qualify, or add commentary."""

    try:
        # A one-line form answer needs no room to ramble, and a long reply
        # would not fit the field anyway.
        return chat(prompt, config, max_tokens=256).strip()
    except AIError:
        return ""
