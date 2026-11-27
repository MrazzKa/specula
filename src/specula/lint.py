"""Детерминированный линтер требований (без LLM).

Правила опираются на ISO/IEC/IEEE 29148:2018 п. 5.2.7 (язык требований: нечёткие и неограниченные
термины, лазейки, неполные ссылки), п. 5.2.5–5.2.6 и IEEE 830 п. 4.3. Срабатывания линтера идут в
отчёт как находки с пометкой «правило» и как подсказки для LLM-этапов.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from .document import Document, clean_inline
from .grounding import Grounder
from .schemas import Block, Finding

Rule = Callable[[Document, Grounder], Iterable[Finding]]
RULES: list[tuple[str, Rule]] = []


def rule(code: str):
    def deco(fn: Rule) -> Rule:
        RULES.append((code, fn))
        return fn

    return deco


def _finding(g: Grounder, *, rule_id: str, scope: str, criterion: str, severity: str, title: str,
             problem: str, fix: str, quotes: list[str]) -> Finding:
    return Finding(
        scope=scope,  # type: ignore[arg-type]
        criterion=criterion,
        severity=severity,  # type: ignore[arg-type]
        title=title,
        problem=problem,
        fix=fix,
        quotes=[q for q in g.locate_all(quotes) if q.found],
        origin="rules",
        stage=f"lint:{rule_id}",
    )


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[А-ЯЁA-Z«\"])", text.strip())
    return [p.strip() for p in parts if len(p.strip()) > 2]


def _content_blocks(doc: Document) -> list[Block]:
    return [b for b in doc.blocks if b.kind != "heading"]


def _in_section(b: Block, *needles: str) -> bool:
    path = " ".join(b.section).lower()
    return any(n in path for n in needles)


DOC_ID_RE = re.compile(r"^\s*(?:\d+\.\s*)?\**([A-ZА-ЯЁ]{1,5}-?\d+(?:\.\d+)*)\.?\**\s")
SERVICE_SECTIONS = ("ревью", "согласующ", "общие сведения", "история изменений")

# ---------------------------------------------------------------- 5.2.7: нечёткие слова

VAGUE = {
    r"\bбыстр\w*": "«быстро» без числовой меры",
    r"\bудобн\w*": "«удобно» — субъективная оценка",
    r"\bинтуитивн\w*": "«интуитивно» — субъективная оценка",
    r"\bсвоевременн\w*": "«своевременно» без срока",
    r"\bоптимальн\w*": "«оптимально» без критерия",
    r"\bдостаточн\w*": "«достаточно» без порога",
    r"\bэффективн\w*": "«эффективно» без метрики",
    r"\bнадёжн\w*|\bнадежн\w*": "«надёжно» без показателя доступности",
    r"\bпри необходимости\b": "лазейка «при необходимости»",
    r"\bпо возможности\b": "лазейка «по возможности»",
    r"\bкак правило\b": "лазейка «как правило»",
    r"\bи т\.\s?д\.|\bи т\.\s?п\.|\bи тому подобн\w*": "открытый перечень «и т. д.»",
    r"\bпримерно\b|\bприблизительно\b|\bоколо\s+\d": "приблизительное значение",
    r"\bмаксимально возможн\w*|\bв кратчайш\w*": "неограниченный термин",
    r"\bи/или\b": "двусмысленное «и/или»",
    r"\bсоответствующ\w*": "неопределённая ссылка «соответствующий»",
    r"\bнекотор\w*|\bразличн\w*": "неопределённое количество",
}


@rule("vague-terms")
def vague_terms(doc: Document, g: Grounder) -> Iterable[Finding]:
    for b in _content_blocks(doc):
        if _in_section(b, *SERVICE_SECTIONS):
            continue
        for sent in _sentences(b.text):
            for pat, why in VAGUE.items():
                m = re.search(pat, sent, re.IGNORECASE)
                if m:
                    nfr = _in_section(b, "нефункц", "производит", "качеств")
                    yield _finding(
                        g, rule_id="vague-terms", scope="requirement", criterion="VER" if nfr else "UNA",
                        severity="major" if nfr else "minor",
                        title=f"Нечёткий термин «{m.group(0)}»",
                        problem=f"В формулировке используется {why} (ISO 29148, п. 5.2.7): разные читатели поймут её по-разному, проверить её нельзя.",
                        fix="Заменить нечёткое слово измеримым значением с единицей и условием измерения.",
                        quotes=[sent],
                    )


# ---------------------------------------------------------------- пустые места и заглушки

PLACEHOLDER = re.compile(
    r"\bTBD\b|\bTODO\b|\bуточня\w*|\bзаполня\w+\s+\w+|\bне заполнен\w*|\bбудет определ\w*|\?\?\?",
    re.IGNORECASE,
)


@rule("placeholders")
def placeholders(doc: Document, g: Grounder) -> Iterable[Finding]:
    for b in _content_blocks(doc):
        m = PLACEHOLDER.search(b.text)
        if m:
            text = b.text if len(b.text) < 160 else m.group(0)
            versioning = "верси" in b.text.lower()
            yield _finding(
                g, rule_id="placeholders", scope="set",
                criterion="S-MOD" if versioning else "S-COM", severity="major",
                title="Не заполнена версия/дата документа" if versioning else f"Раздел не заполнен: «{m.group(0)}»",
                problem=(
                    "Документ не имеет версии и даты: нельзя однозначно сослаться на редакцию, по которой ведутся разработка и тестирование."
                    if versioning
                    else f"В разделе «{b.section[-1] if b.section else '—'}» вместо содержания стоит заглушка — набор требований неполон (ISO 29148, п. 5.2.6 a)."
                ),
                fix="Указать номер версии, дату и историю изменений." if versioning else "Заполнить раздел до передачи в разработку или явно исключить его из объёма.",
                quotes=[text],
            )
        # пустые значения в таблицах параметров: «—»
        if b.kind == "table_row" and not _in_section(b, "ревью", "согласующ"):
            cells = [c.strip() for c in b.text.split("|")]
            dash_values = [c for c in cells[1:] if c in ("—", "-", "–")]
            inline_dash = re.search(r"\b(prod|test|stage)\w*\s*:\s*[—–-]\s*$", b.text, re.IGNORECASE)
            if (dash_values and len(cells) == 2) or inline_dash:
                yield _finding(
                    g, rule_id="placeholders", scope="requirement", criterion="COM", severity="major",
                    title=f"Не заполнено поле «{cells[0]}»",
                    problem=f"Значение поля «{cells[0]}» отсутствует («—»): спецификация неполна для реализации и интеграционного тестирования.",
                    fix=f"Указать значение поля «{cells[0]}» или пометить, что оно не применяется, с обоснованием.",
                    quotes=[b.text],
                )


@rule("unfilled-template")
def unfilled_template(doc: Document, g: Grounder) -> Iterable[Finding]:
    rows = [b for b in doc.blocks if b.kind == "table_row" and re.search(r"Да\s*/\s*Нет", b.text)]
    if len(rows) >= 2:
        yield _finding(
            g, rule_id="unfilled-template", scope="set", criterion="S-COM", severity="major",
            title="Чек-лист ревью требований не заполнен",
            problem=f"В {len(rows)} пунктах чек-листа оставлены варианты «Да / Нет» без отметок: ревью не проводилось, "
                    "в том числе не подтверждены тестируемость, отсутствие противоречий и схема отката.",
            fix="Провести ревью по чек-листу и проставить отметки с примечаниями, особенно по откату и ИБ.",
            quotes=[rows[0].text, rows[-1].text],
        )
    empty = [b for b in doc.blocks if b.kind == "table_row" and set(c.strip() for c in b.text.split("|")) <= {"∅", ""}]
    for b in empty:
        heading = b.section[-1] if b.section else "таблица"
        header = next((h for h in doc.blocks if h.kind == "table_header" and h.section == b.section), None)
        yield _finding(
            g, rule_id="unfilled-template", scope="set",
            criterion="S-VAL" if "соглас" in heading.lower() else "S-COM", severity="major",
            title=f"Пустая таблица «{heading}»",
            problem=f"Таблица «{heading}» не содержит ни одной заполненной строки"
                    + (": требования не согласованы с ответственными подразделениями." if "соглас" in heading.lower() else "."),
            fix="Заполнить таблицу (подразделение, ФИО, подпись/дата согласования).",
            quotes=[header.text if header else heading],
        )


# ---------------------------------------------------------------- единичность


@rule("singularity")
def singularity(doc: Document, g: Grounder) -> Iterable[Finding]:
    for b in doc.blocks:
        if b.kind != "list_item":
            continue
        m = DOC_ID_RE.match(b.text)
        if not m:
            continue
        body = b.text[m.end():]
        sents = _sentences(body)
        if len(sents) >= 2:
            yield _finding(
                g, rule_id="singularity", scope="requirement", criterion="SIN", severity="minor",
                title=f"{m.group(1)} содержит {len(sents)} утверждения",
                problem=f"Пункт {m.group(1)} объединяет {len(sents)} самостоятельных утверждения; их нельзя по отдельности "
                        "трассировать к критериям приёмки и отметить как выполненные (ISO 29148, п. 5.2.5 e).",
                fix=f"Разбить {m.group(1)} на {m.group(1)}.1…{m.group(1)}.{len(sents)} — по одному проверяемому утверждению.",
                quotes=[sents[0], sents[-1]],
            )


# ---------------------------------------------------------------- единицы, время, точка отсчёта

MINOR_UNITS = r"тиын\w*|копе\w*|цент\w*"
MAJOR_UNITS = r"тенге|₸|руб\w*|доллар\w*"


@rule("unit-mix")
def unit_mix(doc: Document, g: Grounder) -> Iterable[Finding]:
    for b in _content_blocks(doc):
        mi = re.search(rf"[^.,;]*\b(?:{MINOR_UNITS})", b.text, re.IGNORECASE)
        ma = re.search(rf"[^.,;]*(?:{MAJOR_UNITS})", b.text, re.IGNORECASE)
        if mi and ma:
            yield _finding(
                g, rule_id="unit-mix", scope="requirement", criterion="UNA", severity="major",
                title="Денежные величины хранятся в разных единицах",
                problem="В одном требовании суммы заданы в разных единицах (минимальная и основная единица валюты). "
                        "Не определено правило пересчёта и округления при сравнении суммы с порогом — риск ошибки в 100 раз.",
                fix="Хранить все суммы в одной единице (например, в тиынах, целым числом) и явно описать преобразование.",
                quotes=[mi.group(0).strip(), ma.group(0).strip()],
            )


TZ_RE = re.compile(r"(?:по|в)\s+(?:Алматы|Астане|Москве|местному времени|времени города)\b", re.IGNORECASE)


@rule("timezone")
def timezone(doc: Document, g: Grounder) -> Iterable[Finding]:
    if re.search(r"UTC|GMT|[+−-]0?\d:00|IANA|Asia/", doc.text):
        return
    for b in _content_blocks(doc):
        for sent in _sentences(b.text):
            m = TZ_RE.search(sent)
            if m:
                yield _finding(
                    g, rule_id="timezone", scope="requirement", criterion="UNA", severity="major",
                    title="Часовой пояс задан названием города",
                    problem=f"«{m.group(0)}» не задаёт смещение UTC явно; в Казахстане часовые пояса менялись (2024), "
                            "и границы месяца для операций около полуночи будут вычислены по-разному.",
                    fix="Указать часовой пояс явно (например, UTC+05:00, Asia/Almaty) и какое время операции берётся: авторизации или проведения.",
                    quotes=[sent],
                )


TIME_LIMIT = re.compile(r"в течение\s+(?:\d+\s*)?(?:секунд\w*|минут\w*|час\w*|мс|сек\.?|мин\.?)", re.IGNORECASE)


@rule("timing")
def timing(doc: Document, g: Grounder) -> Iterable[Finding]:
    for b in _content_blocks(doc):
        for sent in _sentences(b.text):
            if TIME_LIMIT.search(sent) and not re.search(r"перцентил|p9\d|\d+\s*%|процент", sent, re.IGNORECASE):
                yield _finding(
                    g, rule_id="timing", scope="requirement", criterion="VER", severity="major",
                    title="Временное требование без условий измерения",
                    problem="Ограничение по времени не содержит доли запросов (перцентиля), нагрузки и точек начала/окончания "
                            "отсчёта — нельзя построить нагрузочный тест с однозначным критерием прохождения.",
                    fix="Пример: «95% push передаются в сервис отправки не позднее 60 с с момента получения события о проведении, при нагрузке до N событий/с».",
                    quotes=[sent],
                )


# ---------------------------------------------------------------- HTTP API

STATE_CHANGE = re.compile(r"сохран\w*|созда\w*|измен\w*|удал\w*|замен\w*|\bsave\w*|\bcreate\w*|\bupdate\w*|\bdelete\w*", re.IGNORECASE)
REASONS = {
    "200": "ok", "201": "created", "202": "accepted", "204": "no content", "400": "bad request",
    "401": "unauthorized", "403": "forbidden", "404": "not found", "409": "conflict",
    "422": "unprocessable", "429": "too many", "500": "internal server error", "503": "service unavailable",
}


def _api_sections(doc: Document) -> dict[str, list[Block]]:
    groups: dict[str, list[Block]] = {}
    for b in doc.blocks:
        root = b.section[0] if b.section else ""
        groups.setdefault(root, []).append(b)
    return groups


@rule("http")
def http_semantics(doc: Document, g: Grounder) -> Iterable[Finding]:
    for root, blocks in _api_sections(doc).items():
        get_row = next(
            (b for b in blocks if re.search(r"(rest type|method|метод|http)\W.*\bGET\b", b.text, re.IGNORECASE)), None
        )
        if not get_row:
            continue
        changing = [b for b in blocks if b.kind in ("table_row", "list_item", "paragraph") and STATE_CHANGE.search(b.text)]
        if changing:
            ev = changing[0]
            m = STATE_CHANGE.search(ev.text)
            yield _finding(
                g, rule_id="http", scope="requirement", criterion="APP", severity="critical",
                title="Изменение состояния через HTTP GET",
                problem="Метод меняет настройку на сервере, но объявлен как GET. GET по RFC 9110 должен быть безопасным: "
                        "запросы кэшируются прокси, повторяются браузером, параметры (включая cardId) попадают в логи и историю.",
                fix="Использовать PUT /alerts/limit (идемпотентная замена) или POST с телом JSON; для чтения выделить отдельный GET.",
                quotes=[get_row.text, ev.text[: max(60, (m.end() if m else 60) + 30)]],
            )
        ctype = next((b for b in blocks if re.search(r"content-type", b.text, re.IGNORECASE)), None)
        if ctype:
            yield _finding(
                g, rule_id="http", scope="requirement", criterion="COR", severity="minor",
                title="Content-Type задан для запроса без тела",
                problem="Для GET-запроса без тела указан Content-Type: application/json — значение не применяется и вводит в заблуждение.",
                fix="Удалить Content-Type запроса или перенести параметры в тело при смене метода на PUT/POST.",
                quotes=[ctype.text],
            )
        # коды статусов: заголовки разделов с примерами ↔ поясняющий список
        headings = [b for b in blocks if b.kind == "heading" and re.match(r"^\d{3}\b", b.text)]
        for h in headings:
            code = h.text[:3]
            low = h.text.lower()
            for other, reason in REASONS.items():
                if other != code and reason in low and REASONS.get(code, "") not in low:
                    yield _finding(
                        g, rule_id="http", scope="requirement", criterion="COR", severity="major",
                        title=f"Код {code} подписан как «{reason.title()}»",
                        problem=f"Заголовок «{h.text}» сопоставляет коду {code} фразу, соответствующую коду {other}: "
                                "непонятно, какой код должен вернуть сервер.",
                        fix=f"Привести код и описание в соответствие (например, «{code} {REASONS.get(code, '').title()}»).",
                        quotes=[h.text],
                    )
        listed = set()
        for b in blocks:
            listed |= set(re.findall(r"(?:^|\s)([1-5]\d\d)\.\s", " " + b.text)) if b.kind == "paragraph" else set()
        mentioned = []
        for b in blocks:
            for m in re.finditer(r"возвраща\w+\s+([1-5]\d\d)\b", b.text):
                if m.group(1) not in listed:
                    mentioned.append((m.group(1), b))
        for code, b in mentioned:
            yield _finding(
                g, rule_id="http", scope="requirement", criterion="COM", severity="major",
                title=f"Код {code} используется, но не описан в перечне статусов",
                problem=f"Текст требует вернуть {code}, но в перечне статусов метода такого кода нет; заголовок раздела при этом указывает другой код.",
                fix=f"Добавить {code} в перечень статусов с условием и примером ответа, убрать противоречащий заголовок.",
                quotes=[_sentences(b.text)[0] if _sentences(b.text) else b.text],
            )


# ---------------------------------------------------------------- набор: версия, приоритеты, трассировка


@rule("versioning")
def versioning(doc: Document, g: Grounder) -> Iterable[Finding]:
    if re.search(r"(верси[яи]|version|редакци[яи])\s*[:№]?\s*v?\d", doc.text, re.IGNORECASE):
        return
    if re.search(r"верси\w*.{0,40}не заполн", doc.text, re.IGNORECASE):
        return  # уже поймано правилом placeholders
    yield _finding(
        g, rule_id="versioning", scope="set", criterion="S-MOD", severity="major",
        title="У документа нет версии и даты",
        problem="Нельзя однозначно сослаться на редакцию документа и отследить изменения (IEEE 830, п. 4.3.8).",
        fix="Добавить номер версии, дату и таблицу истории изменений.",
        quotes=[doc.title],
    )


@rule("ranking")
def ranking(doc: Document, g: Grounder) -> Iterable[Finding]:
    if re.search(r"приоритет|важност|must|should|could|moscow|критичност|стабильност", doc.text, re.IGNORECASE):
        return
    anchor = next((b.text for b in doc.blocks if b.kind == "heading" and "требован" in b.text.lower()), doc.title)
    yield _finding(
        g, rule_id="ranking", scope="set", criterion="S-RNK", severity="minor",
        title="Требования не ранжированы по важности и стабильности",
        problem="Ни у одного требования нет приоритета или признака стабильности — при нехватке времени непонятно, что можно отложить (IEEE 830, п. 4.3.6).",
        fix="Добавить приоритет (например, MoSCoW) и стабильность к каждому требованию.",
        quotes=[anchor],
    )


@rule("traceability")
def traceability(doc: Document, g: Grounder) -> Iterable[Finding]:
    numbered = [b for b in doc.blocks if b.kind == "list_item" and DOC_ID_RE.match(b.text)]
    if not numbered:
        return
    unnumbered = [
        b for b in doc.blocks
        if b.kind == "paragraph"
        and _in_section(b, "нефункц", "к данным", "к интеграции")
        and not DOC_ID_RE.match(b.text)
    ]
    if unnumbered:
        yield _finding(
            g, rule_id="traceability", scope="set", criterion="S-TRC", severity="minor",
            title="Часть требований не имеет идентификаторов",
            problem="Функциональные требования пронумерованы, а нефункциональные, требования к данным и интеграции — нет; "
                    "на них нельзя сослаться из тест-кейсов и задач.",
            fix="Присвоить идентификаторы (НФ-1, Д-1, И-1…) всем требованиям.",
            quotes=[_sentences(b.text)[0] for b in unnumbered[:3]],
        )
    ac_header = next(
        (b for b in doc.blocks if b.kind == "table_header" and _in_section(b, "приемк", "приёмк")), None
    )
    if ac_header and not re.search(r"\bID\b|№|требован|Ф-", ac_header.text, re.IGNORECASE):
        yield _finding(
            g, rule_id="traceability", scope="set", criterion="S-TRC", severity="major",
            title="Критерии приёмки не связаны с требованиями",
            problem="В таблице критериев приёмки нет идентификаторов и ссылок на Ф-требования — нельзя построить матрицу "
                    "покрытия и увидеть, какие требования не проверяются.",
            fix="Добавить колонки «ID критерия» и «Проверяет требование» (например, КП-1 → Ф-3).",
            quotes=[ac_header.text],
        )


# ---------------------------------------------------------------- запуск


def run_lint(doc: Document, grounder: Grounder | None = None) -> list[Finding]:
    g = grounder or Grounder(doc)
    out: list[Finding] = []
    for _, fn in RULES:
        for f in fn(doc, g):
            if f.quotes:
                out.append(f)
    return out


def lint_hints(findings: list[Finding], line_start: int, line_end: int) -> list[str]:
    hints = []
    for f in findings:
        loc = f.primary_location
        if loc and loc.line_start <= line_end and loc.line_end >= line_start:
            hints.append(f"[{f.criterion}] {f.title}")
    return hints


__all__ = ["run_lint", "lint_hints", "DOC_ID_RE", "clean_inline"]
