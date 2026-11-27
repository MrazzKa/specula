"""Детерминированная «модель» для тестов: отвечает структурированно, не обращаясь к сети.

Специально возвращает и корректные, и ошибочные данные (выдуманную цитату, несуществующий REQ, дубликат),
чтобы проверить заземление цитат, верификацию и сведение отчёта.
"""

from __future__ import annotations

import re

from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from specula.config import Settings
from specula.llm import LLM

SKIP = ("ревью", "согласующ", "общие сведения")


def _prompt(messages) -> str:
    return str(messages[-1].parts[-1].content)


def _extraction(prompt: str) -> dict:
    reqs = []
    for line in prompt.splitlines():
        m = re.match(r"^(B\d{3}) \[(list_item|paragraph|table_row)\] строки (\d+)–(\d+) \| (.*?) \| (.*)$", line)
        if not m:
            continue
        bid, kind, _, _, section, text = m.groups()
        if any(s in section.lower() for s in SKIP) or len(text) < 10:
            continue
        doc = re.match(r"^([A-ZА-ЯЁ]-\d+)\.", text)
        reqs.append(
            {
                "block_ids": [bid],
                "doc_id": doc.group(1) if doc else None,
                "kind": "функциональное" if doc else "прочее",
                "statement": text[:60],
                "quote": text.split(" | ")[0][:120],
            }
        )
    return {"requirements": reqs}


def _assess(prompt: str) -> dict:
    items = []
    blocks = re.findall(r"### (REQ-\d+) .*?\nЦитата: «(.*?)»", prompt, re.S)
    for i, (rid, quote) in enumerate(blocks):
        chars = [{"code": c, "status": "ok", "note": "ок"} for c in ("NEC", "APP", "UNA", "COM", "SIN", "FEA", "VER", "COR", "CNF")]
        findings = []
        if "Алматы" in quote:
            chars[2]["status"] = "issue"
            findings.append(
                {
                    "criterion": "UNA",
                    "severity": "major",
                    "title": "Часовой пояс не задан явно",
                    "quotes": ["Месяц определяется по дате совершения покупки в Алматы"],
                    "problem": "Город вместо смещения UTC.",
                    "fix": "Указать UTC+05:00.",
                }
            )
        if i == 0:
            findings.append(
                {
                    "criterion": "VER",
                    "severity": "minor",
                    "title": "Выдуманная цитата",
                    "quotes": ["этого текста точно нет в документе ни в каком виде"],
                    "problem": "Проверка заземления.",
                    "fix": "—",
                }
            )
        items.append({"rid": rid, "characteristics": chars, "findings": findings})
    items.append({"rid": "REQ-999", "characteristics": [], "findings": []})  # несуществующий
    return {"items": items}


def _set(prompt: str) -> dict:
    codes = re.search(r"ТОЛЬКО по кодам ([A-Z\-, ]+?);", prompt).group(1).split(", ")
    out = {
        "characteristics": [{"code": c, "status": "ok", "summary": "Проверено."} for c in codes],
        "findings": [],
        "coverage": [],
    }
    if "S-CON" in codes:
        out["findings"].append(
            {
                "criterion": "S-CON",
                "severity": "critical",
                "title": "Критерий приёмки противоречит Ф-2",
                "quotes": ["Февральский счётчик вырос на 4 000 ₸", "Месяц определяется по дате совершения покупки в Алматы"],
                "problem": "По Ф-2 покупка 31 января относится к январю.",
                "fix": "Исправить ожидаемый результат: январский счётчик.",
                "related_rids": ["REQ-06"],
            }
        )
    if "S-COM" in codes:
        out["coverage"] = [{"rid": "REQ-05", "covered_by": [], "status": "none", "comment": "нет критериев"}]
    return out


def _verify(prompt: str) -> dict:
    fids = re.findall(r"^(T\d{3}) \|", prompt, re.M)
    decisions = []
    for i, fid in enumerate(fids):
        action = "keep"
        merge_into = None
        if i == 1:
            action = "drop"
        if i == 2 and len(fids) > 3:
            action, merge_into = "merge", fids[3]
        decisions.append({"fid": fid, "action": action, "merge_into": merge_into, "severity": "major", "reason": "тест"})
    return {"decisions": decisions}


def _verdict(prompt: str) -> dict:
    fids = re.findall(r"^(D-\d{3}) \|", prompt, re.M)
    return {
        "dev_ready": "yes",  # пайплайн обязан понизить, если есть критичные
        "test_ready": "yes",
        "summary": "Тестовый итог.",
        "priorities": [{"order": 1, "action": "Исправить противоречие", "fids": fids[:2] + ["D-999"]}],
        "key_risks": ["Риск"],
        "questions": [
            {"addressee": "бизнес-заказчик", "question": "К какому месяцу относить покупку?", "why": "Противоречие.",
             "options": ["по дате покупки", "по дате проведения"], "fids": fids[:1] + ["D-999"]}
        ],
    }


HANDLERS = {
    "LLMExtraction": _extraction,
    "LLMAssessBatch": _assess,
    "LLMSetCheck": _set,
    "LLMVerification": _verify,
    "LLMVerdict": _verdict,
}


def fake(messages, info: AgentInfo) -> ModelResponse:
    tool = info.output_tools[0]
    title = tool.parameters_json_schema.get("title")
    return ModelResponse(parts=[ToolCallPart(tool.name, HANDLERS[title](_prompt(messages)))])


def fake_llm() -> LLM:
    settings = Settings(
        provider="anthropic", deep_model="fake-deep", fast_model="fake-fast", api_key="test", cache_dir=None, batch_size=8
    )
    return LLM(settings, models={"deep": FunctionModel(fake), "fast": FunctionModel(fake)})
