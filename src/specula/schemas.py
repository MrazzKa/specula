"""Модели данных: внутренние структуры и схемы структурированного вывода LLM."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .criteria import INDIVIDUAL_CODES, SET_CODES

Severity = Literal["critical", "major", "minor"]
IndividualCode = Literal["NEC", "APP", "UNA", "COM", "SIN", "FEA", "VER", "COR", "CNF"]
SetCode = Literal["S-COM", "S-CON", "S-FEA", "S-CMP", "S-VAL", "S-RNK", "S-MOD", "S-TRC"]
AnyCode = Literal[
    "NEC", "APP", "UNA", "COM", "SIN", "FEA", "VER", "COR", "CNF",
    "S-COM", "S-CON", "S-FEA", "S-CMP", "S-VAL", "S-RNK", "S-MOD", "S-TRC",
]
assert set(INDIVIDUAL_CODES) == set(IndividualCode.__args__)  # type: ignore[attr-defined]
assert set(SET_CODES) == set(SetCode.__args__)  # type: ignore[attr-defined]

ReqKind = Literal[
    "бизнес-цель",
    "функциональное",
    "нефункциональное",
    "данные",
    "интеграция",
    "интерфейс (UI)",
    "процесс/архитектура",
    "критерий приёмки",
    "API: общие параметры",
    "API: логика",
    "API: параметр запроса",
    "API: ответ",
    "API: статус",
    "прочее",
]


# ---------------------------------------------------------------- документ


class Block(BaseModel):
    """Структурный фрагмент документа (абзац, пункт списка, строка таблицы...)."""

    id: str
    kind: Literal["heading", "paragraph", "list_item", "table_header", "table_row", "code"]
    text: str
    line_start: int
    line_end: int
    section: list[str] = Field(default_factory=list)
    page: int | None = None

    @property
    def section_path(self) -> str:
        return " › ".join(self.section) if self.section else "—"


class Location(BaseModel):
    line_start: int
    line_end: int
    page: int | None = None
    section: str = "—"

    def human(self) -> str:
        lines = (
            f"строка {self.line_start}"
            if self.line_start == self.line_end
            else f"строки {self.line_start}–{self.line_end}"
        )
        page = f"с. {self.page}, " if self.page else ""
        return f"{page}{lines}"


class GroundedQuote(BaseModel):
    text: str
    found: bool
    score: float = 0.0
    location: Location | None = None


# ---------------------------------------------------------------- требования


class Requirement(BaseModel):
    rid: str  # идентификатор в отчёте, REQ-01
    doc_id: str | None  # идентификатор в документе, Ф-1
    kind: str
    statement: str  # краткая формулировка
    quote: str  # дословная цитата
    block_ids: list[str] = Field(default_factory=list)
    location: Location
    origin: Literal["llm", "rules"] = "llm"


class CharacteristicVerdict(BaseModel):
    code: str
    status: Literal["ok", "issue", "na"]
    note: str = ""


class Finding(BaseModel):
    fid: str = ""
    scope: Literal["requirement", "set"]
    rids: list[str] = Field(default_factory=list)
    criterion: str
    severity: Severity
    title: str
    problem: str
    fix: str
    quotes: list[GroundedQuote] = Field(default_factory=list)
    origin: Literal["llm", "rules"] = "llm"
    stage: str = ""
    verifier_note: str = ""

    @property
    def primary_location(self) -> Location | None:
        for q in self.quotes:
            if q.location:
                return q.location
        return None


class RequirementAssessment(BaseModel):
    rid: str
    characteristics: list[CharacteristicVerdict] = Field(default_factory=list)


class SetCharacteristic(BaseModel):
    code: str
    status: Literal["ok", "issue", "na"]
    summary: str


class CoverageRow(BaseModel):
    rid: str
    covered_by: list[str] = Field(default_factory=list)
    status: Literal["covered", "partial", "none"]
    comment: str = ""


class Verdict(BaseModel):
    dev_ready: Literal["no", "conditional", "yes"]
    test_ready: Literal["no", "conditional", "yes"]
    summary: str
    priorities: list[PriorityItem] = Field(default_factory=list)
    key_risks: list[str] = Field(default_factory=list)
    questions: list[ClarifyingQuestion] = Field(default_factory=list)


class ClarifyingQuestion(BaseModel):
    addressee: str = Field(
        description="Кому адресован вопрос: бизнес-заказчик | аналитик | архитектор/разработка | тестирование | безопасность"
    )
    question: str = Field(description="Конкретный вопрос автору ТЗ, на который можно ответить одной фразой или числом.")
    why: str = Field(description="Почему без ответа нельзя начать разработку или тесты (1 предложение).")
    options: list[str] = Field(
        default_factory=list, description="2–3 варианта ответа, которые агент считает разумными (если применимо)."
    )
    fids: list[str] = Field(default_factory=list, description="Связанные нарушения D-xxx.")


class PriorityItem(BaseModel):
    order: int
    action: str
    fids: list[str] = Field(default_factory=list)


Verdict.model_rebuild()


class StageStat(BaseModel):
    name: str
    model: str
    calls: int = 0
    cached_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    seconds: float = 0.0


class Passport(BaseModel):
    document_title: str
    document_file: str
    document_sha256: str
    document_format: str
    run_started: str
    run_finished: str = ""
    duration_s: float = 0.0
    provider: str
    models: dict[str, str]
    agent_name: str = "Specula"
    agent_version: str
    agent_commit: str
    mode: Literal["llm", "offline"]
    stages: list[StageStat] = Field(default_factory=list)

    @property
    def total_calls(self) -> int:
        return sum(s.calls for s in self.stages)

    @property
    def total_cost(self) -> float | None:
        costs = [s.cost_usd for s in self.stages if s.calls]
        if not costs or any(c is None for c in costs):
            return None
        return round(sum(c for c in costs if c is not None), 4)

    @property
    def total_tokens(self) -> tuple[int, int]:
        return (
            sum(s.input_tokens for s in self.stages),
            sum(s.output_tokens for s in self.stages),
        )


class Report(BaseModel):
    passport: Passport
    requirements: list[Requirement]
    assessments: dict[str, RequirementAssessment] = Field(default_factory=dict)
    set_characteristics: list[SetCharacteristic] = Field(default_factory=list)
    coverage: list[CoverageRow] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    rejected: list[Finding] = Field(default_factory=list)
    verdict: Verdict
    warnings: list[str] = Field(default_factory=list)
    source_lines: list[str] = Field(default_factory=list)

    def findings_for(self, rid: str) -> list[Finding]:
        return [f for f in self.findings if f.scope == "requirement" and rid in f.rids]

    @property
    def set_findings(self) -> list[Finding]:
        return [f for f in self.findings if f.scope == "set"]

    def count(self, severity: str) -> int:
        return sum(1 for f in self.findings if f.severity == severity)


# ---------------------------------------------------------------- схемы вывода LLM


class LLMExtractedRequirement(BaseModel):
    block_ids: list[str] = Field(
        description="Идентификаторы блоков (B001...), из которых взято требование. Минимум один."
    )
    doc_id: str | None = Field(
        description="Идентификатор требования в самом документе (например «Ф-1», «HTTP 404»). null, если номера в документе нет."
    )
    kind: str = Field(description="Вид требования, одно из: " + "; ".join(ReqKind.__args__))  # type: ignore[attr-defined]
    statement: str = Field(description="Краткая формулировка требования своими словами, до 20 слов, на русском.")
    quote: str = Field(
        description="Дословная цитата из документа, копия текста без изменений и без markdown-разметки (** и |)."
    )


class LLMExtraction(BaseModel):
    requirements: list[LLMExtractedRequirement]


class LLMFinding(BaseModel):
    criterion: AnyCode = Field(description="Код нарушенного критерия из каталога.")
    severity: Severity
    title: str = Field(description="Суть нарушения в одной строке, до 12 слов.")
    quotes: list[str] = Field(
        description="Одна или несколько ДОСЛОВНЫХ цитат из документа (5–25 слов каждая), на которые опирается нарушение. "
        "Для противоречия — цитаты обеих сторон."
    )
    problem: str = Field(
        description="Объяснение дефекта с привязкой к тексту: что именно не так и к каким последствиям ведёт (1–3 предложения)."
    )
    fix: str = Field(description="Конкретная исправленная формулировка или точное действие для автора требований.")


class LLMCharacteristic(BaseModel):
    code: IndividualCode
    status: Literal["ok", "issue", "na"]
    note: str = Field(description="Короткое обоснование (до 15 слов). Для issue — что нарушено.")


class LLMRequirementCheck(BaseModel):
    rid: str
    characteristics: list[LLMCharacteristic] = Field(description="Ровно 9 оценок — по одной на каждый код NEC…CNF.")
    findings: list[LLMFinding] = Field(default_factory=list)


class LLMAssessBatch(BaseModel):
    items: list[LLMRequirementCheck]


class LLMSetFinding(LLMFinding):
    related_rids: list[str] = Field(
        default_factory=list, description="Идентификаторы требований (REQ-xx), которых касается нарушение."
    )


class LLMSetCharacteristic(BaseModel):
    code: SetCode
    status: Literal["ok", "issue", "na"]
    summary: str = Field(description="Вывод по характеристике со ссылками на REQ-xx (1–3 предложения).")


class LLMSetCheck(BaseModel):
    characteristics: list[LLMSetCharacteristic]
    findings: list[LLMSetFinding] = Field(default_factory=list)
    coverage: list[CoverageRow] = Field(
        default_factory=list,
        description="Только для проверки полноты: для каждого функционального требования — какими критериями приёмки оно покрыто.",
    )


class LLMVerifyDecision(BaseModel):
    fid: str
    action: Literal["keep", "drop", "merge"]
    merge_into: str | None = Field(default=None, description="Для merge — fid находки, в которую сливается эта.")
    severity: Severity
    reason: str = Field(description="Короткое обоснование решения (до 20 слов).")


class LLMVerification(BaseModel):
    decisions: list[LLMVerifyDecision]


class LLMVerdict(BaseModel):
    dev_ready: Literal["no", "conditional", "yes"]
    test_ready: Literal["no", "conditional", "yes"]
    summary: str = Field(description="Итоговый вывод в 3–5 предложениях со ссылками на D-xxx и REQ-xx.")
    priorities: list[PriorityItem] = Field(description="Что исправить в первую очередь: 5–8 пунктов по убыванию важности.")
    key_risks: list[str] = Field(description="3–5 главных рисков, если начать разработку без исправлений.")
    questions: list[ClarifyingQuestion] = Field(
        description="8–15 уточняющих вопросов к автору ТЗ, без ответа на которые нельзя однозначно реализовать и протестировать требования."
    )
