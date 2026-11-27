"""Чтение документа требований (PDF, DOCX, Markdown, TXT, HTML) и разбиение на структурные блоки.

Любой формат сначала приводится к Markdown. Номера строк в отчёте указывают на этот
нормализованный текст (для .md/.txt он совпадает с исходным файлом), для PDF дополнительно
указывается номер страницы. Нормализованный текст сохраняется рядом с отчётом.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from markdown_it import MarkdownIt

from .schemas import Block

SUPPORTED = (".pdf", ".docx", ".md", ".markdown", ".txt", ".html", ".htm")


class DocumentError(RuntimeError):
    pass


@dataclass
class Document:
    path: Path
    fmt: str
    text: str
    sha256: str
    lines: list[str] = field(default_factory=list)
    line_pages: list[int | None] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)

    @property
    def title(self) -> str:
        for b in self.blocks:
            if b.kind == "heading":
                return b.text
        for ln in self.lines:
            if ln.strip():
                return clean_inline(ln)[:120]
        return self.path.stem

    def page_of(self, line_no: int) -> int | None:
        if 1 <= line_no <= len(self.line_pages):
            return self.line_pages[line_no - 1]
        return None

    def numbered(self) -> str:
        """Текст с номерами строк — так документ видит модель."""
        width = len(str(len(self.lines)))
        out = []
        for i, ln in enumerate(self.lines, 1):
            page = self.page_of(i)
            prefix = f"{i:>{width}}"
            if page:
                prefix += f" [с.{page}]"
            out.append(f"{prefix}| {ln}")
        return "\n".join(out)

    def section_at(self, line_no: int) -> list[str]:
        best: list[str] = []
        for i, b in enumerate(self.blocks):
            if b.line_start <= line_no:
                is_title = i == 0 and b.kind == "heading" and not b.section
                best = b.section + ([b.text] if b.kind == "heading" and not is_title else [])
            else:
                break
        return best


# ------------------------------------------------------------------ загрузка


def load(path: str | Path) -> Document:
    path = Path(path)
    if not path.exists():
        raise DocumentError(f"Файл не найден: {path}")
    ext = path.suffix.lower()
    if ext not in SUPPORTED:
        raise DocumentError(f"Формат {ext} не поддерживается. Поддерживаются: {', '.join(SUPPORTED)}")
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    pages: list[int | None] | None = None
    if ext == ".pdf":
        text, pages = _pdf_to_markdown(path)
    elif ext == ".docx":
        text = _docx_to_markdown(path)
    elif ext in (".html", ".htm"):
        text = _html_to_text(_decode(raw))
    else:
        text = _decode(raw)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    lines = text.split("\n")
    if pages is None:
        pages = [None] * len(lines)
    doc = Document(path=path, fmt=ext.lstrip("."), text=text, sha256=sha, lines=lines, line_pages=pages)
    doc.blocks = parse_blocks(text, pages)
    if not any(b.kind != "heading" for b in doc.blocks):
        raise DocumentError("В документе не найдено текста. Если это скан PDF, сначала распознайте его (OCR).")
    return doc


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _pdf_to_markdown(path: Path) -> tuple[str, list[int | None]]:
    chunks: list[tuple[int, str]] = []
    try:
        import pymupdf4llm

        data = pymupdf4llm.to_markdown(str(path), page_chunks=True, show_progress=False)
        for i, ch in enumerate(data, 1):
            page = (ch.get("metadata") or {}).get("page_number") or (ch.get("metadata") or {}).get("page") or i
            chunks.append((int(page), ch.get("text", "")))
    except Exception:
        import pymupdf

        with pymupdf.open(str(path)) as pdf:
            for i, page in enumerate(pdf, 1):
                chunks.append((i, page.get_text("text")))
    lines: list[str] = []
    pages: list[int | None] = []
    for page, txt in chunks:
        for ln in txt.replace("\r", "").split("\n"):
            lines.append(ln)
            pages.append(page)
        lines.append("")
        pages.append(page)
    return "\n".join(lines), pages


def _docx_to_markdown(path: Path) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(str(path))
    out: list[str] = []
    body = d.element.body
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, d)
            text = p.text.strip()
            if not text:
                out.append("")
                continue
            style = (p.style.name or "").lower() if p.style is not None else ""
            m = re.search(r"(heading|заголовок)\s*(\d)", style)
            if m:
                out.append("#" * min(6, int(m.group(2))) + " " + text)
            elif style.startswith("title") or style.startswith("название"):
                out.append("# " + text)
            elif "list" in style or "спис" in style:
                out.append("* " + text)
            else:
                out.append(text)
            out.append("")
        elif tag == "tbl":
            t = Table(child, d)
            rows = []
            for r in t.rows:
                cells = []
                for c in r.cells:
                    cells.append(c.text.replace("\n", " ").replace("|", "/").strip())
                rows.append(cells)
            if not rows:
                continue
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            out.append("| " + " | ".join(rows[0]) + " |")
            out.append("|" + " --- |" * width)
            for r in rows[1:]:
                out.append("| " + " | ".join(r) + " |")
            out.append("")
    return "\n".join(out)


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    for lvl in range(1, 7):
        html = re.sub(rf"(?is)<h{lvl}[^>]*>(.*?)</h{lvl}>", lambda m, lv=lvl: "\n" + "#" * lv + " " + m.group(1) + "\n", html)
    html = re.sub(r"(?is)<li[^>]*>", "\n* ", html)
    html = re.sub(r"(?is)</(p|div|tr|li|table)>|<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</t[dh]>", " | ", html)
    html = re.sub(r"(?s)<[^>]+>", "", html)
    import html as h

    return h.unescape(html)


# ------------------------------------------------------------------ разбиение на блоки


def clean_inline(s: str) -> str:
    s = re.sub(r"\*\*|__|`", "", s)
    s = re.sub(r"^\s*[#>]+\s*", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def parse_blocks(text: str, pages: list[int | None] | None = None) -> list[Block]:
    md = MarkdownIt("commonmark").enable("table")
    tokens = md.parse(text)
    src_lines = text.split("\n")
    blocks: list[Block] = []
    headings: list[tuple[int, str]] = []
    pages = pages or []

    def page_for(line: int) -> int | None:
        return pages[line - 1] if 0 < line <= len(pages) else None

    def section() -> list[str]:
        return [t for _, t in headings]

    def add(kind: str, text_: str, start0: int, end0: int) -> None:
        text_ = clean_inline(text_)
        if not text_:
            return
        start, end = start0 + 1, max(start0 + 1, end0)
        while end > start and not src_lines[end - 1].strip():
            end -= 1
        blocks.append(
            Block(
                id=f"B{len(blocks) + 1:03d}",
                kind=kind,  # type: ignore[arg-type]
                text=text_,
                line_start=start,
                line_end=end,
                section=section(),
                page=page_for(start),
            )
        )

    i = 0
    list_depth = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == "heading_open":
            level = int(tok.tag[1])
            content = tokens[i + 1].content
            is_title = level == 1 and not blocks  # заголовок документа не входит в путь разделов
            while headings and headings[-1][0] >= level:
                headings.pop()
            if tok.map:
                add("heading", content, tok.map[0], tok.map[1])
            if not is_title:
                headings.append((level, clean_inline(content)))
            i += 3
            continue
        if tok.type in ("bullet_list_open", "ordered_list_open"):
            list_depth += 1
        elif tok.type in ("bullet_list_close", "ordered_list_close"):
            list_depth -= 1
        elif tok.type == "list_item_open" and list_depth == 1 and tok.map:
            # собираем весь текст пункта, включая вложенные списки
            depth, j, parts = 1, i + 1, []
            while j < len(tokens) and depth:
                t = tokens[j]
                if t.type == "list_item_open":
                    depth += 1
                elif t.type == "list_item_close":
                    depth -= 1
                elif t.type == "inline":
                    parts.append(t.content)
                j += 1
            marker = (tok.info + ". ") if tok.info else ""
            add("list_item", marker + " ".join(parts), tok.map[0], tok.map[1])
            i = j
            continue
        elif tok.type == "paragraph_open" and list_depth == 0 and tok.map:
            add("paragraph", tokens[i + 1].content, tok.map[0], tok.map[1])
        elif tok.type in ("fence", "code_block") and tok.map:
            add("code", tok.content, tok.map[0], tok.map[1])
        elif tok.type == "tr_open" and tok.map:
            cells, j = [], i + 1
            is_header = False
            while tokens[j].type != "tr_close":
                if tokens[j].type == "th_open":
                    is_header = True
                if tokens[j].type == "inline":
                    cells.append(clean_inline(tokens[j].content) or "∅")
                j += 1
            add("table_header" if is_header else "table_row", " | ".join(cells), tok.map[0], tok.map[1])
            i = j
            continue
        i += 1
    return blocks
