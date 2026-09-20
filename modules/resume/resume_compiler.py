"""
LaTeX resume compiler.

Takes the structured resume dict (resume.json), renders it into the Jinja2
template at modules/resume/templates/base.tex, and shells out to pdflatex.

The template is fixed and human-written; only the *data* varies.  That is
deliberate: the per-job tailoring step edits JSON, never LaTeX, so a bad
model response can produce a strange bullet but never an uncompilable file.

Bullet text carries emphasis as **markdown bold**, which the `tex` filter
converts to a LaTeX bold command after escaping.  Anything the data contains
is escaped first, so a stray % or & in a job description can't break the build.

Usage:
    from modules.resume.resume_compiler import ResumeCompiler

    compiler = ResumeCompiler(config["resume"])
    pdf_path = compiler.compile(resume_data, name="resume_acme_swe")
"""

import json
import os
import re
import subprocess

from jinja2 import Environment, FileSystemLoader

# ── LaTeX escaping ─────────────────────────────────────────────────────────

_TEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
# One pass over the string so nothing gets double-escaped.
_TEX_RE = re.compile("|".join(re.escape(k) for k in _TEX_SPECIAL))

# Applied after escaping, so these intentionally emit raw LaTeX.
_UNICODE = {
    "–": "--",
    "—": "---",
    "→": r"$\rightarrow$",
    "≥": r"$\geq$",
    "≤": r"$\leq$",
    "×": r"$\times$",
    "’": "'",
    "‘": "`",
    "“": "``",
    "”": "''",
}

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)

# Repo root, so config paths work regardless of the caller's cwd (the Flask
# worker and the APScheduler thread don't necessarily share one).
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _abs(path: str) -> str:
    # abspath, not just join: config uses forward slashes, so joining alone
    # yields mixed separators that compare unequal to the same real path.
    # resumes.pdf_path is keyed on this string, so spelling has to be stable.
    return os.path.abspath(path if os.path.isabs(path) else os.path.join(_ROOT, path))


def tex_escape(value) -> str:
    r"""Escape LaTeX specials, map unicode, then expand **bold** to \textbf{}."""
    s = "" if value is None else str(value)
    s = _TEX_RE.sub(lambda m: _TEX_SPECIAL[m.group()], s)
    for uni, repl in _UNICODE.items():
        s = s.replace(uni, repl)
    # A lambda, not a replacement template: re.sub would read "\t" as a tab.
    return _BOLD_RE.sub(lambda m: "\\textbf{" + m.group(1) + "}", s)


# ── Compiler ───────────────────────────────────────────────────────────────

class ResumeCompiler:
    def __init__(self, config: dict):
        # config is the "resume" sub-dict of the app config
        self.template_path = _abs(config.get("template", "modules/resume/templates/base.tex"))
        self.output_dir = _abs(config.get("output_dir", "output/resumes"))
        self.compiler = config.get("latex_compiler", "pdflatex")
        # MiKTeX prompts to install missing packages; --enable-installer makes it
        # just do it. Harmless to drop from config on a TeX Live box.
        self.extra_args = config.get("latex_args", ["--enable-installer"])
        self.timeout_s = config.get("latex_timeout_s", 180)

    def compile(
        self,
        data: dict,
        output_dir: str | None = None,
        name: str = "resume",
        max_pages: int | None = 1,
    ) -> str:
        """
        Render the template with `data` and compile it to PDF.

        Returns the absolute path of the generated PDF.
        Raises RuntimeError if no PDF came out, or if it ran past `max_pages`
        (pass None to skip that check). Per-job tailoring can lengthen bullets,
        and a two-page resume is a broken one — so this fails loudly.
        """
        out_dir = os.path.abspath(output_dir or self.output_dir)
        os.makedirs(out_dir, exist_ok=True)

        tex_path = os.path.join(out_dir, f"{name}.tex")
        with open(tex_path, "w", encoding="utf-8") as f:
            f.write(self._render_template(data))

        pdf_path = self._run_latex(tex_path, out_dir)

        if max_pages is not None:
            pages = self._page_count(os.path.join(out_dir, f"{name}.log"))
            if pages and pages > max_pages:
                raise RuntimeError(
                    f"Resume came out {pages} pages (max {max_pages}): "
                    f"the tailored content is too long. See {name}.tex in {out_dir}."
                )
        return pdf_path

    @staticmethod
    def _page_count(log_path: str) -> int | None:
        """Read the page count out of pdflatex's own summary line.

        DOTALL matters: pdflatex hard-wraps the log at ~79 columns, so this
        line is routinely split mid-path and a newline lands inside the match.
        """
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                m = re.search(
                    r"Output written on .*?\((\d+) pages?", f.read(), re.DOTALL
                )
                return int(m.group(1)) if m else None
        except OSError:
            return None

    def _render_template(self, data: dict) -> str:
        """Return the rendered LaTeX source string."""
        template_dir = os.path.dirname(os.path.abspath(self.template_path))
        env = Environment(
            loader=FileSystemLoader(template_dir),
            # Alternate delimiters so Jinja2 doesn't fight LaTeX's braces
            block_start_string="((*",
            block_end_string="*))",
            variable_start_string="(((",
            variable_end_string=")))",
            comment_start_string="((#",
            comment_end_string="#))",
            trim_blocks=True,
            lstrip_blocks=True,
        )
        env.filters["tex"] = tex_escape
        template = env.get_template(os.path.basename(self.template_path))
        return template.render(**data)

    def _run_latex(self, tex_path: str, out_dir: str) -> str:
        """Invoke pdflatex and return the resulting PDF path."""
        base = os.path.splitext(os.path.basename(tex_path))[0]
        pdf_path = os.path.join(out_dir, f"{base}.pdf")

        if os.path.exists(pdf_path):
            os.remove(pdf_path)   # don't mistake a stale PDF for a fresh build

        try:
            result = subprocess.run(
                [
                    self.compiler,
                    "-interaction=nonstopmode",
                    *self.extra_args,
                    "-output-directory", out_dir,
                    tex_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                # Without this, a MiKTeX package prompt blocks forever and takes
                # the calling worker thread with it. DEVNULL turns it into EOF.
                stdin=subprocess.DEVNULL,
                timeout=self.timeout_s,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"{self.compiler} timed out after {self.timeout_s}s — a missing "
                f"LaTeX package usually causes this. Check {base}.log in {out_dir}."
            ) from None

        # pdflatex often exits non-zero on recoverable warnings but still emits
        # a PDF, so trust the artifact over the return code.
        if not os.path.exists(pdf_path):
            raise RuntimeError(
                f"LaTeX produced no PDF (exit {result.returncode}):\n"
                + self._error_tail(os.path.join(out_dir, f"{base}.log"), result.stdout)
            )
        return pdf_path

    @staticmethod
    def _error_tail(log_path: str, stdout: str | None) -> str:
        """Pull the actual LaTeX errors out of the .log; fall back to stdout.

        MiKTeX writes to the console rather than our pipe, so stdout is often
        empty — the .log is the dependable source.
        """
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
            errors = [ln for ln in lines if ln.startswith("!")]
            if errors:
                return "\n".join(errors[:10])
            return "\n".join(lines[-30:])
        except OSError:
            return "\n".join((stdout or "").splitlines()[-30:]) or "(no log produced)"


def load_resume(path: str | None = None) -> dict:
    """Load the master resume data (resume.json at the repo root by default)."""
    with open(_abs(path or "resume.json"), encoding="utf-8") as f:
        return json.load(f)


if __name__ == "__main__":
    # Self-check: escaping rules, then a real end-to-end compile.
    assert tex_escape("100% & rising") == r"100\% \& rising"
    assert tex_escape("**bold** text") == r"\textbf{bold} text"
    assert tex_escape("GD&T") == r"GD\&T"
    assert tex_escape("Al 5000→6000") == r"Al 5000$\rightarrow$6000"
    assert tex_escape("a_b #1 {x}") == r"a\_b \#1 \{x\}"
    # Escaping must run before bold expansion, never corrupting the \textbf we add
    assert tex_escape("**90%**") == r"\textbf{90\%}"
    print("escaping OK")

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    compiler = ResumeCompiler({
        "template": os.path.join(root, "modules/resume/templates/base.tex"),
        "output_dir": os.path.join(root, "output/resumes"),
    })
    pdf = compiler.compile(load_resume(os.path.join(root, "resume.json")))
    size = os.path.getsize(pdf)
    assert size > 10_000, f"PDF suspiciously small: {size} bytes"
    print(f"compiled OK -> {pdf} ({size:,} bytes)")
