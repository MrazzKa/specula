"""Пайплайн агента: чтение → линтер → нарезка → проверка требований → проверка набора → верификация → итог."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import prompts
from .config import Settings
from .criteria import BY_CODE, INDIVIDUAL_CODES, SET_CODES, SEVERITY_ORDER, SEVERITY_RU
from .document import Document, load
from .grounding import Grounder, normalize
from .lint import DOC_ID_RE, SERVICE_SECTIONS, run_lint
from .llm import LLM, LLMError
from .schemas import (
    Block,
    CharacteristicVerdict,
    CoverageRow,
    Finding,
    GroundedQuote,
    LLMAssessBatch,
    LLMExtraction,
    LLMFinding,
    LLMSetCheck,
    LLMVerdict,
    LLMVerification,
    Location,
    Passport,
    PriorityItem,
    Report,
    Requirement,
    RequirementAssessment,
    SetCharacteristic,
    StageStat,
    Verdict,
)
from .version import agent_commit, agent_version

EventFn = Callable[[dict[str, Any]], Awaitable[None] | None]

STAGES = {
    "load": "Чтение документа",
    "lint": "Детерминированные проверки (линтер)",
    "extract": "Нарезка требований",
    "assess": "Проверка каждого требования",
    "set": "Проверка набора требований",
    "verify": "Верификация находок",
    "synth": "Итог и приоритеты",
}


class Pipeline:
    def __init__(
        self,
        settings: Settings | None,
        *,
        offline: bool = False,
        llm: LLM | None = None,
        on_event: EventFn | None = None,
    ):
        self.offline = offline or settings is None
        self.settings = settings
        self.llm = None if self.offline else (llm or LLM(settings))  # type: ignore[arg-type]
        self.on_event = on_event
        self.warnings: list[str] = []
        self.lint_stat = StageStat(name="lint", model="правила (без LLM)", cost_usd=0.0)

    # ------------------------------------------------------------------ события

    async def emit(self, stage: str, status: str, message: str = "", **data: Any) -> None:
        if not self.on_event:
            return
        ev = {"stage": stage, "title": STAGES.get(stage, stage), "status": status, "message": message, **data}
        res = self.on_event(ev)
        if inspect.isawaitable(res):
            await res

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    # ------------------------------------------------------------------ запуск

    async def run(self, path: str | Path) -> Report:
        started = datetime.now().astimezone()
        t0 = time.perf_counter()

        await self.emit("load", "start", str(path))
        doc = load(path)
        grounder = Grounder(doc)
        await self.emit("load", "done", f"{len(doc.lines)} строк, {len(doc.blocks)} блоков", title_doc=doc.title)

        await self.emit("lint", "start")
        t = time.perf_counter()
        lint_findings = run_lint(doc, grounder)
        self.lint_stat.seconds = time.perf_counter() - t
        await self.emit("lint", "done", f"{len(lint_findings)} срабатываний правил")

        await self.emit("extract", "start")
        requirements = await self.extract(doc, grounder)
        await self.emit("extract", "done", f"{len(requirements)} требований",
                        requirements=[{"rid": r.rid, "doc_id": r.doc_id, "statement": r.statement} for r in requirements])

        self._attach_lint(lint_findings, requirements)

        await self.emit("assess", "start")
        assessments, req_findings = await self.assess(doc, grounder, requirements, lint_findings)
        await self.emit("assess", "done", f"{len(req_findings)} находок по отдельным требованиям")

        await self.emit("set", "start")
        set_chars, coverage, set_findings = await self.check_set(doc, grounder, requirements, req_findings + lint_findings)
        await self.emit("set", "done", f"{len(set_findings)} находок по набору")

        await self.emit("verify", "start")
        findings, rejected = await self.verify(doc, lint_findings + req_findings + set_findings)
        await self.emit("verify", "done", f"подтверждено {len(findings)}, отклонено {len(rejected)}")

        self._finalize_characteristics(requirements, assessments, findings)
        set_chars = self._finalize_set(set_chars, findings)

        await self.emit("synth", "start")
        verdict = await self.synthesize(doc, requirements, findings)
        await self.emit("synth", "done", verdict.dev_ready)

        finished = datetime.now().astimezone()
        stages = [self.lint_stat] + (list(self.llm.stats.values()) if self.llm else [])
        passport = Passport(
            document_title=doc.title,
            document_file=Path(path).name,
            document_sha256=doc.sha256,
            document_format=doc.fmt.upper(),
            run_started=started.isoformat(timespec="seconds"),
            run_finished=finished.isoformat(timespec="seconds"),
            duration_s=round(time.perf_counter() - t0, 1),
            provider=self.settings.provider if self.settings and not self.offline else "нет (офлайн-режим)",
            models=(
                {
                    "Нарезка требований": self.settings.fast_id,
                    "Проверка требований, набора, верификация, итог": self.settings.deep_id,
                }
                if self.settings and not self.offline
                else {"Все этапы": "детерминированные правила (LLM не использовалась)"}
            ),
            agent_version=agent_version(),
            agent_commit=agent_commit(),
            mode="offline" if self.offline else "llm",
            stages=stages,
        )
        return Report(
            passport=passport,
            requirements=requirements,
            assessments=assessments,
            set_characteristics=set_chars,
            coverage=coverage,
            findings=findings,
            rejected=rejected,
            verdict=verdict,
            warnings=self.warnings,
            source_lines=doc.lines,
        )

    # ------------------------------------------------------------------ нарезка

    async def extract(self, doc: Document, g: Grounder) -> list[Requirement]:
        if self.llm:
            try:
                out = await self.llm.run(
                    "extract", "fast", prompts.base_instructions(doc), prompts.extract_prompt(doc.blocks), LLMExtraction
                )
                reqs = self._from_llm_extraction(doc, g, out)
                if reqs:
                    return reqs
                self.warn("Модель не выделила ни одного требования — использована нарезка по правилам.")
            except LLMError as e:
                self.warn(f"Нарезка моделью не удалась ({e}) — использована нарезка по правилам.")
        return rule_based_extraction(doc)

    def _from_llm_extraction(self, doc: Document, g: Grounder, out: LLMExtraction) -> list[Requirement]:
        by_id = {b.id: b for b in doc.blocks}
        tmp: list[Requirement] = []
        seen: set[tuple] = set()
        for e in out.requirements:
            blocks = [by_id[i] for i in e.block_ids if i in by_id]
            gq = g.locate(e.quote)
            quote = e.quote
            if gq.found and gq.location:
                loc = gq.location
                if blocks:  # не даём цитате «уехать» за пределы указанных блоков
                    lo, hi = min(b.line_start for b in blocks), max(b.line_end for b in blocks)
                    if loc.line_end < lo or loc.line_start > hi:
                        loc = _loc_from_blocks(doc, blocks)
                        quote = blocks[0].text[:300]
            elif blocks:
                loc = _loc_from_blocks(doc, blocks)
                quote = blocks[0].text[:300]
                self.warn(f"Цитата требования «{e.quote[:60]}…» не найдена дословно — взят текст блока {blocks[0].id}.")
            else:
                self.warn(f"Требование «{e.statement[:60]}» отброшено: нет ни цитаты, ни блока в документе.")
                continue
            key = (loc.line_start, loc.line_end, normalize(quote)[:80])
            if key in seen:
                continue
            seen.add(key)
            tmp.append(
                Requirement(
                    rid="", doc_id=(e.doc_id or None), kind=e.kind, statement=e.statement.strip(),
                    quote=quote.strip(), block_ids=[b.id for b in blocks], location=loc, origin="llm",
                )
            )
        tmp.sort(key=lambda r: (r.location.line_start, r.location.line_end))
        for i, r in enumerate(tmp, 1):
            r.rid = f"REQ-{i:02d}"
        return tmp

    # ------------------------------------------------------------------ линтер → требования

    @staticmethod
    def _attach_lint(lint_findings: list[Finding], reqs: list[Requirement]) -> None:
        for f in lint_findings:
            rids: list[str] = []
            for q in f.quotes:
                if not q.location:
                    continue
                for r in reqs:
                    if r.location.line_start <= q.location.line_end and r.location.line_end >= q.location.line_start:
                        if r.rid not in rids:
                            rids.append(r.rid)
            # для требований-строк одной строкой берём наиболее узкое совпадение
            f.rids = rids
            if f.scope == "requirement" and not rids:
                f.scope = "set"

    # ------------------------------------------------------------------ проверка требований

    async def assess(
        self, doc: Document, g: Grounder, reqs: list[Requirement], lint_findings: list[Finding]
    ) -> tuple[dict[str, RequirementAssessment], list[Finding]]:
        assessments: dict[str, RequirementAssessment] = {r.rid: RequirementAssessment(rid=r.rid) for r in reqs}
        if not self.llm or not reqs:
            return assessments, []
        hints: dict[str, list[str]] = {}
        for f in lint_findings:
            for rid in f.rids:
                hints.setdefault(rid, []).append(f"[{f.criterion}] {f.title}")
        size = max(1, self.settings.batch_size)  # type: ignore[union-attr]
        batches = [reqs[i : i + size] for i in range(0, len(reqs), size)]
        instructions = prompts.base_instructions(doc)
        by_rid = {r.rid: r for r in reqs}
        findings: list[Finding] = []
        done = 0

        async def run_batch(batch: list[Requirement]) -> None:
            nonlocal done
            pending = list(batch)
            for attempt in range(2):
                try:
                    out = await self.llm.run(  # type: ignore[union-attr]
                        "assess", "deep", instructions, prompts.assess_prompt(pending, hints), LLMAssessBatch
                    )
                except LLMError as e:
                    self.warn(f"Проверка {pending[0].rid}…{pending[-1].rid} не выполнена: {e}")
                    return
                got = set()
                for item in out.items:
                    rid = item.rid.strip()
                    if rid not in by_rid or rid in got:
                        continue
                    got.add(rid)
                    assessments[rid] = RequirementAssessment(
                        rid=rid,
                        characteristics=[
                            CharacteristicVerdict(code=c.code, status=c.status, note=c.note) for c in item.characteristics
                        ],
                    )
                    for lf in item.findings:
                        f = self._ground_finding(g, lf, scope="requirement", rids=[rid], stage="assess",
                                                 fallback=by_rid[rid])
                        if f:
                            findings.append(f)
                pending = [r for r in pending if r.rid not in got]
                if not pending:
                    break
            if pending:
                self.warn("Модель не вернула оценку для: " + ", ".join(r.rid for r in pending))
            done += 1
            await self.emit("assess", "progress", f"пакет {done}/{len(batches)}", progress=done / len(batches))

        await asyncio.gather(*(run_batch(b) for b in batches))
        return assessments, findings

    def _ground_finding(
        self,
        g: Grounder,
        lf: LLMFinding,
        *,
        scope: str,
        rids: list[str],
        stage: str,
        fallback: Requirement | None,
    ) -> Finding | None:
        quotes = [q for q in g.locate_all(lf.quotes) if q.found]
        note = ""
        if not quotes:
            if fallback is None:
                self.warn(f"Находка «{lf.title}» отброшена: ни одна цитата не найдена в документе.")
                return None
            quotes = [GroundedQuote(text=fallback.quote, found=True, score=100.0, location=fallback.location)]
            note = "Цитата модели не совпала с текстом дословно; находка привязана к месту требования."
        return Finding(
            scope=scope,  # type: ignore[arg-type]
            rids=rids,
            criterion=lf.criterion,
            severity=lf.severity,
            title=lf.title.strip(),
            problem=lf.problem.strip(),
            fix=lf.fix.strip(),
            quotes=quotes,
            origin="llm",
            stage=stage,
            verifier_note=note,
        )

    # ------------------------------------------------------------------ проверка набора

    async def check_set(
        self, doc: Document, g: Grounder, reqs: list[Requirement], known: list[Finding]
    ) -> tuple[list[SetCharacteristic], list[CoverageRow], list[Finding]]:
        if not self.llm:
            return [], [], []
        instructions = prompts.base_instructions(doc)
        by_rid = {r.rid: r for r in reqs}
        chars: list[SetCharacteristic] = []
        coverage: list[CoverageRow] = []
        findings: list[Finding] = []

        async def run(kind: str) -> None:
            try:
                out = await self.llm.run(  # type: ignore[union-attr]
                    f"set:{kind}", "deep", instructions, prompts.set_prompt(kind, reqs, known), LLMSetCheck
                )
            except LLMError as e:
                self.warn(f"Проверка набора ({kind}) не выполнена: {e}")
                return
            allowed = prompts.SET_FOCUS[kind][0]
            for c in out.characteristics:
                if c.code in allowed:
                    chars.append(SetCharacteristic(code=c.code, status=c.status, summary=c.summary))
            for lf in out.findings:
                rids = [r for r in lf.related_rids if r in by_rid]
                f = self._ground_finding(
                    g, lf, scope="set", rids=rids, stage=f"set:{kind}",
                    fallback=by_rid[rids[0]] if rids else None,
                )
                if f:
                    findings.append(f)
            if kind == "completeness":
                coverage.extend(c for c in out.coverage if c.rid in by_rid)
            await self.emit("set", "progress", f"проход «{kind}» завершён")

        await asyncio.gather(*(run(k) for k in prompts.SET_FOCUS))
        order = {c: i for i, c in enumerate(SET_CODES)}
        chars.sort(key=lambda c: order.get(c.code, 99))
        return chars, coverage, findings

    # ------------------------------------------------------------------ верификация

    async def verify(self, doc: Document, findings: list[Finding]) -> tuple[list[Finding], list[Finding]]:
        findings = _premerge(findings)
        for i, f in enumerate(findings, 1):
            f.fid = f"T{i:03d}"
        rejected: list[Finding] = []
        kept = list(findings)

        if self.llm and findings:
            decisions = {}
            chunks = [findings[i : i + 220] for i in range(0, len(findings), 220)]  # один вызов — видны все дубли
            try:
                outs = await asyncio.gather(
                    *(
                        self.llm.run("verify", "deep", prompts.base_instructions(doc), prompts.verify_prompt(ch), LLMVerification)
                        for ch in chunks
                    )
                )
                for out in outs:
                    for d in out.decisions:
                        decisions[d.fid.strip()] = d
            except LLMError as e:
                self.warn(f"Верификация не выполнена ({e}) — находки оставлены без проверки рецензентом.")
            by_fid = {f.fid: f for f in findings}
            kept = []
            merges: list[tuple[Finding, str]] = []
            for f in findings:
                d = decisions.get(f.fid)
                if d is None:
                    kept.append(f)
                    continue
                f.severity = d.severity
                if d.action == "drop":
                    f.verifier_note = d.reason
                    rejected.append(f)
                elif d.action == "merge" and d.merge_into and d.merge_into in by_fid and d.merge_into != f.fid:
                    merges.append((f, d.merge_into))
                else:
                    if d.action == "merge":
                        f.verifier_note = (f.verifier_note + " " + d.reason).strip()
                    kept.append(f)
            kept_ids = {f.fid for f in kept}
            for f, target_id in merges:
                target = by_fid[target_id]
                if target_id not in kept_ids:
                    kept.append(f)  # цель слияния отклонена — сохраняем исходную находку
                    kept_ids.add(f.fid)
                    continue
                _absorb(target, f)
                if f.origin == "rules" or target.origin == "rules":
                    target.verifier_note = (target.verifier_note + " Подтверждено правилом линтера.").strip()
        else:
            kept = _dedupe(findings)

        kept.sort(
            key=lambda f: (
                SEVERITY_ORDER[f.severity],
                0 if f.scope == "requirement" else 1,
                f.primary_location.line_start if f.primary_location else 10**6,
            )
        )
        for i, f in enumerate(kept, 1):
            f.fid = f"D-{i:03d}"
        for i, f in enumerate(rejected, 1):
            f.fid = f"X-{i:03d}"
        return kept, rejected

    # ------------------------------------------------------------------ сведение характеристик

    @staticmethod
    def _finalize_characteristics(
        reqs: list[Requirement], assessments: dict[str, RequirementAssessment], findings: list[Finding]
    ) -> None:
        for r in reqs:
            a = assessments.setdefault(r.rid, RequirementAssessment(rid=r.rid))
            given = {c.code: c for c in a.characteristics}
            mine = [f for f in findings if r.rid in f.rids and f.criterion in INDIVIDUAL_CODES]
            final = []
            for code in INDIVIDUAL_CODES:
                hits = [f for f in mine if f.criterion == code]
                prev = given.get(code)
                if hits:
                    final.append(CharacteristicVerdict(code=code, status="issue", note=", ".join(f.fid for f in hits)))
                elif prev and prev.status == "na":
                    final.append(prev)
                elif prev:
                    final.append(CharacteristicVerdict(code=code, status="ok", note=prev.note if prev.status == "ok" else ""))
                else:
                    final.append(CharacteristicVerdict(code=code, status="na", note="не оценивалось моделью"))
            a.characteristics = final

    @staticmethod
    def _finalize_set(chars: list[SetCharacteristic], findings: list[Finding]) -> list[SetCharacteristic]:
        given = {c.code: c for c in chars}
        out = []
        for code in SET_CODES:
            hits = [f for f in findings if f.criterion == code]
            prev = given.get(code)
            summary = prev.summary if prev else ""
            if hits:
                ids = ", ".join(f.fid for f in hits)
                out.append(SetCharacteristic(code=code, status="issue", summary=(summary + f" Нарушения: {ids}.").strip()))
            elif prev and prev.status == "na":
                out.append(prev)
            else:
                out.append(SetCharacteristic(code=code, status="ok", summary=summary or "Нарушений не выявлено."))
        return out

    # ------------------------------------------------------------------ итог

    async def synthesize(self, doc: Document, reqs: list[Requirement], findings: list[Finding]) -> Verdict:
        crit = [f for f in findings if f.severity == "critical"]
        major = [f for f in findings if f.severity == "major"]
        verdict: Verdict | None = None
        if self.llm:
            try:
                out = await self.llm.run(
                    "synth", "deep", prompts.base_instructions(doc), prompts.synth_prompt(len(reqs), findings), LLMVerdict
                )
                valid = {f.fid for f in findings}
                verdict = Verdict(
                    dev_ready=out.dev_ready,
                    test_ready=out.test_ready,
                    summary=out.summary.strip(),
                    priorities=[
                        PriorityItem(order=i, action=p.action.strip(), fids=[x for x in p.fids if x in valid])
                        for i, p in enumerate(sorted(out.priorities, key=lambda p: p.order), 1)
                    ],
                    key_risks=out.key_risks,
                    questions=[
                        q.model_copy(update={"fids": [x for x in q.fids if x in valid]}) for q in out.questions
                    ],
                )
            except LLMError as e:
                self.warn(f"Итог моделью не сформирован ({e}) — использован детерминированный итог.")
        if verdict is None:
            verdict = _rule_verdict(reqs, findings)
        # жёсткое правило: при критичных дефектах документ не готов к разработке
        if crit:
            verdict.dev_ready = "no"
            if verdict.test_ready == "yes":
                verdict.test_ready = "conditional"
        elif major and verdict.dev_ready == "yes":
            verdict.dev_ready = "conditional"
        return verdict


# ---------------------------------------------------------------------- вспомогательное


def _loc_from_blocks(doc: Document, blocks: list[Block]) -> Location:
    ls = min(b.line_start for b in blocks)
    return Location(
        line_start=ls,
        line_end=max(b.line_end for b in blocks),
        page=doc.page_of(ls),
        section=blocks[0].section_path,
    )


def _overlap(a: Finding, b: Finding) -> bool:
    for qa in a.quotes:
        for qb in b.quotes:
            la, lb = qa.location, qb.location
            if la and lb and la.line_start <= lb.line_end and lb.line_start <= la.line_end:
                return True
    return False


def _absorb(target: Finding, f: Finding) -> None:
    for q in f.quotes:
        if all(normalize(q.text) != normalize(x.text) for x in target.quotes):
            target.quotes.append(q)
    for r in f.rids:
        if r not in target.rids:
            target.rids.append(r)
    if SEVERITY_ORDER[f.severity] < SEVERITY_ORDER[target.severity]:
        target.severity = f.severity


def _premerge(findings: list[Finding]) -> list[Finding]:
    """Детерминированное слияние очевидных дублей до рецензента: тот же критерий, пересекающиеся цитаты
    и близкие заголовки (или находка линтера, повторяющая находку LLM в том же месте)."""
    from rapidfuzz import fuzz

    out: list[Finding] = []
    for f in sorted(findings, key=lambda x: (x.origin == "rules", SEVERITY_ORDER[x.severity], -len(x.problem))):
        dup = None
        for g in out:
            if f.criterion != g.criterion or not _overlap(f, g):
                continue
            sim = fuzz.token_set_ratio(normalize(f.title), normalize(g.title))
            if sim >= 72 or (f.origin == "rules" and g.origin == "llm" and sim >= 50):
                dup = g
                break
        if dup:
            _absorb(dup, f)
            if f.origin == "rules" and "правилом линтера" not in dup.verifier_note:
                dup.verifier_note = (dup.verifier_note + " Подтверждено правилом линтера.").strip()
        else:
            out.append(f)
    return out


def _dedupe(findings: list[Finding]) -> list[Finding]:
    out: list[Finding] = []
    seen: set[tuple] = set()
    for f in findings:
        loc = f.primary_location
        key = (f.criterion, tuple(sorted(f.rids)), loc.line_start if loc else None, normalize(f.title)[:40])
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


SKIP_ROWS = {"author", "developer", "gitlab project", "framework", "поле", "parameter"}
KIND_BY_SECTION = [
    ("цел", "бизнес-цель"),
    ("архитектур", "процесс/архитектура"),
    ("bpmn", "процесс/архитектура"),
    ("sequence", "процесс/архитектура"),
    ("схема", "процесс/архитектура"),
    ("дизайн", "интерфейс (UI)"),
    ("ui", "интерфейс (UI)"),
    ("функциональн", "функциональное"),
    ("нефункциональн", "нефункциональное"),
    ("данн", "данные"),
    ("интеграц", "интеграция"),
    ("приемк", "критерий приёмки"),
    ("приёмк", "критерий приёмки"),
    ("логика", "API: логика"),
    ("правил", "API: логика"),
    ("параметр", "API: параметр запроса"),
    ("request", "API: параметр запроса"),
    ("ответ", "API: ответ"),
    ("статус", "API: статус"),
    ("общие параметры", "API: общие параметры"),
]


def _kind_for(block: Block) -> str:
    path = " ".join(block.section).lower()
    kind = "прочее"
    for needle, k in KIND_BY_SECTION:
        if needle in path:
            kind = k  # побеждает последнее совпадение (самый вложенный раздел)
    if kind == "нефункциональное" or "нефункц" in path:
        return "нефункциональное"
    return kind


def rule_based_extraction(doc: Document) -> list[Requirement]:
    """Нарезка без LLM: пункты списков, абзацы и строки таблиц в разделах требований."""
    reqs: list[Requirement] = []
    for b in doc.blocks:
        if b.kind in ("heading", "table_header", "code"):
            continue
        if not b.section:
            continue
        if any(s in " ".join(b.section).lower() for s in SERVICE_SECTIONS):
            continue
        if b.kind == "paragraph" and len(b.text) < 12:
            continue
        cells = [c.strip() for c in b.text.split("|")]
        if b.kind == "table_row" and cells[0].lower() in SKIP_ROWS:
            continue
        doc_id = None
        m = DOC_ID_RE.match(b.text)
        if m:
            doc_id = m.group(1)
        elif b.kind == "list_item" and re.match(r"^\d+\.", b.text):
            doc_id = f"{b.section[-1]}, п. {b.text.split('.')[0]}"
        elif b.kind == "table_row" and "приемк" not in " ".join(b.section).lower() and "приёмк" not in " ".join(b.section).lower():
            doc_id = cells[0]
        elif b.section and re.match(r"^\d{3}\b", b.section[-1]):
            doc_id = b.section[-1][:3]
        reqs.append(
            Requirement(
                rid=f"REQ-{len(reqs) + 1:02d}",
                doc_id=doc_id,
                kind=_kind_for(b),
                statement=(b.text[:110] + "…") if len(b.text) > 110 else b.text,
                quote=b.text[:300],
                block_ids=[b.id],
                location=Location(line_start=b.line_start, line_end=b.line_end, page=b.page, section=b.section_path),
                origin="rules",
            )
        )
    return reqs


def _rule_verdict(reqs: list[Requirement], findings: list[Finding]) -> Verdict:
    crit = [f for f in findings if f.severity == "critical"]
    major = [f for f in findings if f.severity == "major"]
    dev = "no" if crit else ("conditional" if major else "yes")
    test = "no" if crit else ("conditional" if major else "yes")
    top = (crit + major)[:8]
    return Verdict(
        dev_ready=dev,  # type: ignore[arg-type]
        test_ready=test,  # type: ignore[arg-type]
        summary=(
            f"Проверено требований: {len(reqs)}. Подтверждено нарушений: {len(findings)} "
            f"(критичных — {len(crit)}, существенных — {len(major)}). "
            + ("Есть критичные дефекты, блокирующие разработку: " + ", ".join(f.fid for f in crit[:6]) + "." if crit else
               "Критичных дефектов не выявлено.")
        ),
        priorities=[
            PriorityItem(order=i, action=f"{f.title} — {f.fix}", fids=[f.fid]) for i, f in enumerate(top, 1)
        ],
        key_risks=[],
    )


__all__ = ["Pipeline", "rule_based_extraction", "STAGES", "SEVERITY_RU", "BY_CODE"]
