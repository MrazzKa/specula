"""Привязка цитат к тексту документа.

Каждая цитата, которую вернула модель, ищется в исходном тексте: сначала точно (после
нормализации регистра, кавычек, тире и markdown-разметки), затем нечётко (rapidfuzz).
Найденная цитата получает номера строк, страницу и раздел. Находки без подтверждённых
цитат в отчёт не попадают — так агент не может «придумать» дефект.
"""

from __future__ import annotations

import bisect
import re

from rapidfuzz import fuzz

from .document import Document
from .schemas import GroundedQuote, Location

_TRANS = str.maketrans(
    {
        "ё": "е",
        "Ё": "е",
        "«": '"',
        "»": '"',
        "“": '"',
        "”": '"',
        "„": '"',
        "’": "'",
        "‘": "'",
        "—": "-",
        "–": "-",
        "−": "-",
        " ": " ",
        " ": " ",
        " ": " ",
        "…": " ",
        "∅": " ",
    }
)

FUZZY_THRESHOLD = 80.0  # ниже — считаем, что цитата выдумана или перефразирована


def normalize(s: str) -> str:
    s = s.translate(_TRANS).lower()
    s = re.sub(r"\*\*|__|`|\\", "", s)
    s = re.sub(r"\s*\|\s*", " ", s)
    s = re.sub(r"^\s*(?:[#>*\-]+|\d+\.)\s+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


class Grounder:
    def __init__(self, doc: Document):
        self.doc = doc
        parts: list[str] = []
        self.offsets: list[int] = []
        pos = 0
        for ln in doc.lines:
            n = normalize(ln)
            self.offsets.append(pos)
            parts.append(n)
            pos += len(n) + 1
        self.text = " ".join(parts)

    def _line_of(self, offset: int) -> int:
        return max(1, bisect.bisect_right(self.offsets, offset))

    def _location(self, start: int, end: int) -> Location:
        ls, le = self._line_of(start), self._line_of(max(start, end - 1))
        return Location(
            line_start=ls,
            line_end=le,
            page=self.doc.page_of(ls),
            section=" › ".join(self.doc.section_at(ls)) or "—",
        )

    def locate(self, quote: str) -> GroundedQuote:
        q = normalize(quote).strip(" .\"'")
        if len(q) < 3:
            return GroundedQuote(text=quote, found=False)
        # цитата с многоточием — проверяем каждую часть, место берём по первой
        pieces = [p.strip(" .") for p in re.split(r"\.\.\.|…", quote) if len(normalize(p).strip(" .")) >= 3]
        if len(pieces) > 1:
            located = [self.locate(p) for p in pieces]
            if all(g.found for g in located):
                locs = [g.location for g in located if g.location]
                loc = Location(
                    line_start=min(l.line_start for l in locs),
                    line_end=max(l.line_end for l in locs),
                    page=locs[0].page,
                    section=locs[0].section,
                )
                return GroundedQuote(text=quote, found=True, score=min(g.score for g in located), location=loc)
            return GroundedQuote(text=quote, found=False, score=min(g.score for g in located))

        idx = self.text.find(q)
        if idx >= 0:
            return GroundedQuote(text=quote, found=True, score=100.0, location=self._location(idx, idx + len(q)))
        al = fuzz.partial_ratio_alignment(q, self.text, score_cutoff=FUZZY_THRESHOLD)
        if al is not None and al.score >= FUZZY_THRESHOLD:
            return GroundedQuote(
                text=quote,
                found=True,
                score=round(al.score, 1),
                location=self._location(al.dest_start, al.dest_end),
            )
        return GroundedQuote(text=quote, found=False, score=0.0)

    def locate_all(self, quotes: list[str]) -> list[GroundedQuote]:
        seen: set[str] = set()
        out = []
        for q in quotes:
            key = normalize(q)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(self.locate(q))
        return out
