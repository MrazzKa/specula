from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from specula.cli import app
from specula.document import load
from specula.evaluate import evaluate
from specula.grounding import Grounder
from specula.lint import run_lint
from specula.pipeline import Pipeline
from specula.render import render_html, render_markdown, write_all

from .fake_llm import fake_llm

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "examples" / "requirements.md"
GOLDEN = ROOT / "golden" / "requirements.golden.yaml"


def test_document_blocks():
    d = load(DOC)
    assert d.title == "Уведомление о расходах по карте"
    f1 = next(b for b in d.blocks if b.text.startswith("Ф-1."))
    assert (f1.line_start, f1.kind) == (37, "list_item")
    assert "Функциональные требования" in f1.section
    rows = [b for b in d.blocks if b.kind == "table_row" and "1 500" in b.text]
    assert rows and rows[0].line_start == 63


def test_grounding():
    g = Grounder(load(DOC))
    exact = g.locate("Месяц определяется по дате совершения покупки в Алматы")
    assert exact.found and exact.location.line_start == 38 and exact.score == 100
    table = g.locate("REST type | GET")
    assert table.found and table.location.line_start == 104
    ellipsis = g.locate("Держатель активной карты KZT … По умолчанию уведомление выключено")
    assert ellipsis.found and ellipsis.location.line_start == 37
    assert not g.locate("Система должна поддерживать биометрическую аутентификацию").found


def test_lint_rules():
    findings = run_lint(load(DOC))
    titles = {f.title for f in findings}
    assert "Изменение состояния через HTTP GET" in titles
    assert "Денежные величины хранятся в разных единицах" in titles
    assert any(f.criterion == "S-TRC" for f in findings)
    assert all(q.found and q.location for f in findings for q in f.quotes)


async def test_offline_pipeline(tmp_path):
    report = await Pipeline(None, offline=True).run(DOC)
    assert len(report.requirements) > 30
    assert report.verdict.dev_ready == "no"  # есть критичный GET
    md = render_markdown(report)
    for section in ("## 1. Паспорт прогона", "## 2. Как агент нарезал требования", "## 3. Проверка каждого требования",
                    "## 4. Проверка всего набора требований", "## 5. Сводка", "## 6. Итог"):
        assert section in md
    assert "<script" not in render_html(report)
    written = write_all(report, tmp_path / "r.md", {"md", "html", "json"})
    data = json.loads(written["json"].read_text(encoding="utf-8"))
    assert data["summary"]["requirements"] == len(report.requirements)
    assert evaluate(report, GOLDEN).recall_core >= 0.4


async def test_llm_pipeline_with_fake_model():
    events = []
    llm = fake_llm()
    report = await Pipeline(llm.settings, llm=llm, on_event=events.append).run(DOC)

    assert report.passport.mode == "llm"
    rids = [r.rid for r in report.requirements]
    assert rids == [f"REQ-{i:02d}" for i in range(1, len(rids) + 1)]
    assert "REQ-999" not in report.assessments
    # каждая цитата в отчёте найдена в документе
    assert all(q.found and q.location for f in report.findings for q in f.quotes)
    # выдуманная цитата не попала в отчёт как есть — либо привязана к месту требования, либо отброшена
    assert not any(q.text.startswith("этого текста точно нет") for f in report.findings for q in f.quotes)
    # противоречие уровня набора найдено и подтверждено цитатами обеих сторон
    con = [f for f in report.findings if f.criterion == "S-CON"]
    assert con and {q.location.line_start for q in con[0].quotes} >= {38, 64}
    # верификатор отработал: есть отклонённые, нумерация D-xxx сквозная
    assert report.rejected
    assert [f.fid for f in report.findings] == [f"D-{i:03d}" for i in range(1, len(report.findings) + 1)]
    # итог: модель сказала «yes», но при критичных дефектах пайплайн обязан ответить «no»
    if report.count("critical"):
        assert report.verdict.dev_ready == "no"
    assert all(x.startswith("D-") and x != "D-999" for p in report.verdict.priorities for x in p.fids)
    assert report.verdict.questions and all(x != "D-999" for q in report.verdict.questions for x in q.fids)
    assert "## 7. Уточняющие вопросы к автору ТЗ" in render_markdown(report)
    # характеристики сведены с находками
    for r in report.requirements:
        a = report.assessments[r.rid]
        assert len(a.characteristics) == 9
        for c in a.characteristics:
            has = any(f.criterion == c.code and r.rid in f.rids for f in report.findings)
            assert (c.status == "issue") == has
    assert {e["stage"] for e in events} >= {"load", "lint", "extract", "assess", "set", "verify", "synth"}
    assert report.passport.total_calls >= 6


def test_cli_offline(tmp_path):
    out = tmp_path / "report.md"
    res = CliRunner().invoke(app, ["run", str(DOC), str(out), "--offline", "--formats", "md,json"])
    assert res.exit_code == 0, res.output
    assert out.exists() and out.with_suffix(".json").exists()
    assert "Паспорт прогона" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("ext", [".docx"])
def test_docx_input(tmp_path, ext):
    import docx

    d = docx.Document()
    d.add_heading("Тестовый документ", 1)
    d.add_heading("Функциональные требования", 2)
    d.add_paragraph("Ф-1. Система должна быстро отправлять уведомление.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Поле", "Значение"
    t.cell(1, 0).text, t.cell(1, 1).text = "Swagger", "—"
    p = tmp_path / f"doc{ext}"
    d.save(p)
    doc = load(p)
    assert doc.title == "Тестовый документ"
    titles = {f.title for f in run_lint(doc)}
    assert any("быстр" in t for t in titles)
    assert "Не заполнено поле «Swagger»" in titles
