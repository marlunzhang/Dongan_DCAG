"""Extract local text and tables only. Links, images and embedded files are not opened."""

from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO

import pdfplumber
from docx import Document
from docx.table import Table as WordTable
from lxml import html
from pypdf import PdfReader

from app.rules.office import MAX_UPLOAD, checked_office

Rows = list[list[str]]
_HTML_TABLE = re.compile(r"<table\b[^>]*>.*?</table\s*>", re.I | re.S)
_MAX_CELLS = 150_000


@dataclass
class Table:
    source: str
    rows: Rows


@dataclass
class DocumentText:
    text: str
    tables: list[Table]

    def sections(self, limit: int = 3000) -> list[str]:
        chunks = []
        for chapter in re.split(r"(?m)(?=^#{1,5}\s+|^\d+(?:\.\d+)*\s+\D)", self.text):
            if chapter.strip():
                chunks.extend(chapter[n:n + limit] for n in range(0, len(chapter), limit))
        return chunks


def _cell(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _html_rows(fragment: str) -> Rows:
    # OCR exports commonly encode an entire appendix as one HTML line with rowspans.
    tree = html.fromstring(fragment, parser=html.HTMLParser(no_network=True, huge_tree=False))
    grid: dict[tuple[int, int], str] = {}
    rows = []
    for r, tr in enumerate(tree.xpath(".//tr")):
        col = 0
        for cell in tr.xpath("./th|./td"):
            while (r, col) in grid:
                col += 1
            height = int(cell.get("rowspan", "1"))
            width = int(cell.get("colspan", "1"))
            if not 1 <= height <= 5000 or not 1 <= width <= 128 or col + width > 128:
                raise ValueError("合并单元格范围超限")
            value = _cell(" ".join(cell.itertext()))
            for y in range(r, r + height):
                for x in range(col, col + width):
                    grid[y, x] = value
                    if len(grid) > _MAX_CELLS:
                        raise ValueError("文档表格过大")
            col += width
        while (r, col) in grid:
            col += 1
        rows.append([grid.get((r, x), "") for x in range(col)])
    return rows


def _markdown(text: str) -> DocumentText:
    tables = []

    def add_html(match):
        tables.append(Table(f"HTML 表 {len(tables) + 1}", _html_rows(match.group())))
        return "\n" * (match.group().count("\n") + 1)

    text = _HTML_TABLE.sub(add_html, text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]+\)", r"\1", text)
    prose, block = [], []
    for n, line in enumerate(text.splitlines() + [""], 1):
        if "|" in line:
            parts = re.split(r"(?<!\\)\|", line.strip().strip("|"))
            block.append([_cell(v.replace(r"\|", "|").replace("<br>", " ")) for v in parts])
            continue
        if block:
            if len(block) >= 2 and all(re.fullmatch(r":?-{2,}:?", c) for c in block[1]):
                tables.append(Table(f"第 {n - len(block)} 行", [block[0], *block[2:]]))
            else:
                prose.extend(" ".join(row) for row in block)
            block = []
        prose.append(line)
    return DocumentText("\n".join(prose), tables)


def _word(data: bytes) -> DocumentText:
    document = Document(checked_office(data, "word/document.xml"))
    tables, paragraphs = [], []
    for element in document.iter_inner_content():
        if isinstance(element, WordTable):
            rows = [[_cell(cell.text) for cell in row.cells] for row in element.rows]
            tables.append(Table(f"Word 表 {len(tables) + 1}", rows))
        else:
            title = element.style and element.style.name.startswith(("Title", "Heading"))
            paragraphs.append(("# " if title else "") + element.text)
    return DocumentText("\n".join(paragraphs), tables)


def _pdf(data: bytes) -> DocumentText:
    reader = PdfReader(BytesIO(data), strict=False)
    if reader.is_encrypted or len(reader.pages) > 300:
        raise ValueError("请提供未加密且不超过 300 页的文字版 PDF")
    pages = [page.extract_text() or "" for page in reader.pages]
    if not any(p.strip() for p in pages):
        raise ValueError("PDF 缺少文字层，请先在授权环境转换扫描件")
    tables = []
    with pdfplumber.open(BytesIO(data)) as pdf:
        for index, page in enumerate(pdf.pages, 1):
            grids = page.find_tables()
            for number, grid in enumerate(grids, 1):
                tables.append(Table(f"第 {index} 页表 {number}",
                                    [[_cell(x) for x in row] for row in grid.extract()]))
            if grids:
                # Keep table cells out of the prose sent for optional completion.
                # A skipped example inventory must not reappear via PDF text extraction.
                boxes = [grid.bbox for grid in grids]

                def outside_table(obj):
                    x = (obj["x0"] + obj["x1"]) / 2
                    y = (obj["top"] + obj["bottom"]) / 2
                    return not any(x0 <= x <= x1 and y0 <= y <= y1 for x0, y0, x1, y1 in boxes)

                pages[index - 1] = page.filter(outside_table).extract_text() or ""
            page.close()
    result = _markdown("\n".join(pages))
    result.tables.extend(tables)
    return result


def read_document(data: bytes, fmt: str) -> DocumentText:
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("请提供不超过 12 MiB 的文字版文件")
    if fmt not in ("md", "docx", "pdf"):
        raise ValueError("仅支持 Markdown、DOCX 和文字版 PDF")
    try:
        if fmt == "md":
            result = _markdown(data.decode("utf-8-sig"))
        else:
            result = _word(data) if fmt == "docx" else _pdf(data)
    except UnicodeError as error:
        raise ValueError("Markdown 须使用 UTF-8 编码") from error
    except ValueError:
        raise
    except Exception as error:
        raise ValueError("无法解析文件，请检查文件类型和完整性") from error
    if not result.tables and not result.text.strip():
        raise ValueError("未找到文字或表格，请先转换扫描件")
    if len(result.text) > 1_000_000 or sum(len(row) for t in result.tables for row in t.rows) > _MAX_CELLS:
        raise ValueError("文档过大，请按章节拆分")
    return result
