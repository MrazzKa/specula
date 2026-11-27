"""Самопроверка агента на эталоне.

Эталон — YAML со списком заранее известных дефектов документа: для каждого заданы строки, к которым
должна быть привязана находка, и ключевые слова, которые должны встретиться в её заголовке, описании или
исправлении (цитаты не учитываются — иначе «совпадёт» любая находка в том же месте). Метрика — recall:
доля эталонных дефектов, которые агент нашёл. Находки вне эталона показываются отдельно: это не обязательно
ложные срабатывания — эталон неполон.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml
from rich.console import Console
from rich.table import Table

from .grounding import normalize
from .schemas import Finding, Report


@dataclass
class GoldenItem:
    id: str
    title: str
    lines: list[int]
    keywords: list[str]
    severity: str = "major"
    core: bool = True


@dataclass
class EvalResult:
    items: list[tuple[GoldenItem, list[str]]] = field(default_factory=list)
    extras: list[Finding] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return sum(1 for _, m in self.items if m) / max(1, len(self.items))

    @property
    def recall_core(self) -> float:
        core = [(g, m) for g, m in self.items if g.core]
        return sum(1 for _, m in core if m) / max(1, len(core))


def load_golden(path: str | Path) -> list[GoldenItem]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return [
        GoldenItem(
            id=str(d["id"]),
            title=d["title"],
            lines=[int(x) for x in d.get("lines", [])],
            keywords=[normalize(k) for k in d.get("keywords", [])],
            severity=d.get("severity", "major"),
            core=bool(d.get("core", True)),
        )
        for d in data["defects"]
    ]


def _matches(g: GoldenItem, f: Finding) -> bool:
    if g.lines:
        hit = False
        for q in f.quotes:
            loc = q.location
            if loc and any(loc.line_start <= ln <= loc.line_end for ln in g.lines):
                hit = True
                break
        if not hit:
            return False
    text = normalize(" ".join([f.title, f.problem, f.fix]))
    return any(k in text for k in g.keywords)


def evaluate(report: Report, golden_path: str | Path) -> EvalResult:
    golden = load_golden(golden_path)
    res = EvalResult()
    used: set[str] = set()
    for g in golden:
        matched = [f.fid for f in report.findings if _matches(g, f)]
        used.update(matched)
        res.items.append((g, matched))
    res.extras = [f for f in report.findings if f.fid not in used]
    return res


def print_eval(res: EvalResult, console: Console) -> None:
    t = Table(title="Сверка с эталоном")
    t.add_column("ID")
    t.add_column("Эталонный дефект")
    t.add_column("Найден")
    for g, m in res.items:
        mark = f"[green]✓ {', '.join(m[:4])}[/]" if m else "[red]✗[/]"
        t.add_row(g.id + ("" if g.core else "*"), g.title, mark)
    console.print(t)
    console.print(
        f"Recall по основным дефектам: [bold]{res.recall_core:.0%}[/]; по всему эталону: [bold]{res.recall:.0%}[/] "
        f"({sum(1 for _, m in res.items if m)}/{len(res.items)}). "
        f"Находок вне эталона: {len(res.extras)} (* — расширенный эталон)."
    )
