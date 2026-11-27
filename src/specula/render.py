"""Отчёт: Markdown (основной), HTML, PDF (через WeasyPrint) и JSON."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from .criteria import BY_CODE, INDIVIDUAL_CODES, SET_CODES, SEVERITY_RU
from .schemas import Finding, Report

READY_RU = {"no": "Нет", "conditional": "С оговорками", "yes": "Да"}
READY_ICON = {"no": "❌", "conditional": "⚠️", "yes": "✅"}
STATUS_ICON = {"ok": "✅", "issue": "❌", "na": "—"}
SEV_ICON = {"critical": "🔴", "major": "🟠", "minor": "🟡"}

CATEGORY = {
    "VER": "Непроверяемые",
    "S-CON": "Противоречивые",
    "COR": "Противоречивые / некорректные",
    "COM": "Неполные",
    "S-COM": "Неполные",
    "UNA": "Двусмысленные",
    "APP": "Лишние проектные решения / неуместные",
    "SIN": "Неединичные",
    "FEA": "Невыполнимые",
    "NEC": "Избыточные",
    "CNF": "Несоответствие шаблону",
}


def category(f: Finding) -> str:
    return CATEGORY.get(f.criterion, BY_CODE[f.criterion].name if f.criterion in BY_CODE else f.criterion)


def _cell(s: object) -> str:
    return str(s if s is not None else "—").replace("|", "\\|").replace("\n", " ").strip() or "—"


def _trunc(s: str, n: int = 140) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _env() -> Environment:
    env = Environment(
        loader=PackageLoader("specula", "templates"),
        undefined=StrictUndefined,
        autoescape=select_autoescape(enabled_extensions=("html.j2",), default_for_string=False),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.tests["contains"] = lambda seq, item: item in (seq or [])
    env.filters.update(
        cell=_cell,
        trunc=_trunc,
        sev=lambda s: SEVERITY_RU.get(s, s),
        sev_icon=lambda s: SEV_ICON.get(s, ""),
        status_icon=lambda s: STATUS_ICON.get(s, s),
        ready=lambda s: READY_RU.get(s, s),
        ready_icon=lambda s: READY_ICON.get(s, ""),
        crit_name=lambda c: BY_CODE[c].name if c in BY_CODE else c,
        crit_ref=lambda c: BY_CODE[c].ref if c in BY_CODE else "",
        category=category,
        money=lambda x: "н/д" if x is None else f"${x:.2f}",
    )
    return env


def context(report: Report) -> dict:
    findings = report.findings
    sev = Counter(f.severity for f in findings)
    by_crit = Counter(f.criterion for f in findings)
    by_kind = Counter(r.kind for r in report.requirements)
    clean = [r for r in report.requirements if not report.findings_for(r.rid)]
    cats: dict[str, dict[str, int]] = {}
    for f in findings:
        if f.severity in ("critical", "major"):
            cats.setdefault(category(f), {"critical": 0, "major": 0})[f.severity] += 1
    return {
        "r": report,
        "p": report.passport,
        "sev": sev,
        "by_crit": sorted(by_crit.items(), key=lambda kv: (-kv[1], kv[0])),
        "by_kind": sorted(by_kind.items(), key=lambda kv: -kv[1]),
        "clean": clean,
        "categories": sorted(cats.items(), key=lambda kv: (-kv[1]["critical"], -kv[1]["major"])),
        "critical": [f for f in findings if f.severity == "critical"],
        "ind_codes": INDIVIDUAL_CODES,
        "set_codes": SET_CODES,
        "by_code": BY_CODE,
        "show_source": report.passport.document_format not in ("MD", "MARKDOWN", "TXT"),
    }


def render_markdown(report: Report) -> str:
    return _env().get_template("report.md.j2").render(**context(report))


def render_html(report: Report) -> str:
    return _env().get_template("report.html.j2").render(**context(report))


def render_pdf(html: str, out: Path) -> bool:
    try:
        from weasyprint import HTML  # type: ignore
    except Exception:  # нет системных библиотек pango/cairo
        return False
    try:
        HTML(string=html).write_pdf(str(out))
    except Exception:
        return False
    return True


def render_json(report: Report) -> str:
    data = report.model_dump(mode="json", exclude={"source_lines"})
    data["summary"] = {
        "requirements": len(report.requirements),
        "findings": len(report.findings),
        "by_severity": dict(Counter(f.severity for f in report.findings)),
        "dev_ready": report.verdict.dev_ready,
        "test_ready": report.verdict.test_ready,
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


def write_all(report: Report, out: Path, formats: set[str]) -> dict[str, Path]:
    """Записывает отчёт. out — путь к основному файлу (.md, .html, .pdf или .json)."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    stem = out.with_suffix("")
    main_fmt = out.suffix.lower().lstrip(".") or "md"
    formats = set(formats) | {main_fmt}
    written: dict[str, Path] = {}
    html = None
    if "md" in formats:
        p = out if main_fmt == "md" else stem.with_suffix(".md")
        p.write_text(render_markdown(report), encoding="utf-8")
        written["md"] = p
    if "html" in formats or "pdf" in formats:
        html = render_html(report)
    if "html" in formats:
        p = out if main_fmt == "html" else stem.with_suffix(".html")
        p.write_text(html, encoding="utf-8")  # type: ignore[arg-type]
        written["html"] = p
    if "pdf" in formats:
        p = out if main_fmt == "pdf" else stem.with_suffix(".pdf")
        if render_pdf(html, p):  # type: ignore[arg-type]
            written["pdf"] = p
    if "json" in formats:
        p = out if main_fmt == "json" else stem.with_suffix(".json")
        p.write_text(render_json(report), encoding="utf-8")
        written["json"] = p
    src = Path(str(stem) + ".source.txt")
    width = len(str(len(report.source_lines)))
    src.write_text(
        "\n".join(f"{i:>{width}}| {ln}" for i, ln in enumerate(report.source_lines, 1)), encoding="utf-8"
    )
    written["source"] = src
    return written
