import re
from collections import defaultdict
from zipfile import BadZipFile

from lxml.etree import XMLSyntaxError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import or_, select

from .models import Chunk, Document
from .storage import store, worksheet_vertical_merges

TABLE_ROW = re.compile(r"(?P<table>工作表 .+ |表\d+)?第(?P<row>\d+)行(?: · 字符(?P<offset>\d+))?")
CELL_SEPARATOR = re.compile(r"(?<= )\|(?= )|^\|(?= )|(?<= )\|$")
HEADER_LABEL = re.compile(
    r"序号|类别|名称|姓名|年级|专业|班级|班主任(?:姓名|职称)?|辅导员(?:姓名)?|职称|岗位|职务|负责人|联系人|"
    r"课程|课程名称|考核方式|日期|时间|地点|单位|分值|得分|项目|指标|评分标准|评分项目|计分标准|"
    r"加分标准|级别|等级/名次|国家A\+类赛事记分|备注|说明|链接|地址|电话"
)
HEADER_SCAN_ROWS = 12


def row_cells(fragments):
    indexed_parts = sorted(fragments.items())
    if not indexed_parts or indexed_parts[0][0] != 1:
        return None
    _, row = indexed_parts[0]
    for (previous_offset, previous), (offset, part) in zip(indexed_parts, indexed_parts[1:]):
        # Legacy excerpts were trimmed after slicing into 800 characters with a 650-character stride.
        max_overlap = min(800 + previous_offset - offset, len(previous), len(part))
        if offset - previous_offset <= 650 and max_overlap == len(part) and previous.endswith(part):
            continue
        overlap = next((n for n in range(max_overlap, 99, -1) if previous.endswith(part[:n])), None)
        if overlap is None:
            return None
        row += part[overlap:]
    return [cell.strip() for cell in CELL_SEPARATOR.split(row)]


def table_header(rows, row_number, cells):
    candidates = [(number, values) for number, values in sorted(rows.items()) if number <= row_number
                  and values and len(values) == len(cells) and sum(bool(value) for value in values) >= 2]
    for number, values in reversed(candidates):
        if sum(bool(HEADER_LABEL.fullmatch(value)) for value in values) >= 2:
            return number, values, False
    if candidates:
        number, values = candidates[0]
        if number < row_number and all(not value or re.fullmatch(r"[\u4e00-\u9fffA-Za-z_ /（）()]{1,20}", value)
                                       for value in values):
            return number, values, True
    return None


def indexed_merges(db, selected_rows):
    documents = {document for document, table in selected_rows if table.startswith("工作表 ")}
    merges = {}
    if not documents:
        return merges
    for document, storage_key in db.execute(select(Document.id, Document.storage_key).where(
            Document.id.in_(documents), Document.storage_key.endswith(".xlsx", autoescape=True))):
        try:
            book = load_workbook(store.path(storage_key), read_only=True, data_only=True, keep_links=False)
            try:
                for sheet in book:
                    key = (document, f"工作表 {sheet.title} ")
                    if key in selected_rows:
                        numbers = selected_rows[key]
                        merges[key] = [(column, top, bottom) for column, top, bottom in worksheet_vertical_merges(sheet)
                                       if any(top < number <= bottom for number in numbers)]
            finally:
                book.close()
        except (OSError, ValueError, KeyError, BadZipFile, InvalidFileException, XMLSyntaxError):
            # Older installations may have indexed rows without a readable original workbook.
            continue
    return merges


def with_table_context(db, citations):
    matches = [TABLE_ROW.fullmatch(source.get("location") or "") if source.get("document_id") else None
               for source in citations]
    selected_rows = defaultdict(set)
    for source, match in zip(citations, matches, strict=True):
        if match:
            table = match["table"] or ""
            selected_rows[(source["document_id"], table)].add(int(match["row"]))
    if not selected_rows:
        return citations

    merges = indexed_merges(db, selected_rows)
    locations = defaultdict(set)
    for (document, table), selected in selected_rows.items():
        numbers = set(range(1, HEADER_SCAN_ROWS + 1))
        for number in selected:
            numbers.update(range(max(1, number - 4), number + 1))
        numbers.update(top for _, top, _ in merges.get((document, table), ()))
        locations[document].update(f"{table}第{number}行" for number in numbers)
    filters = [
        (Chunk.document_id == document) & or_(
            Chunk.location.in_(sorted(bases)),
            *(Chunk.location.startswith(f"{base} · 字符", autoescape=True) for base in sorted(bases)),
        )
        for document, bases in locations.items()
    ]
    fragments = defaultdict(lambda: defaultdict(dict))
    for document, location, excerpt in db.execute(
            select(Chunk.document_id, Chunk.location, Chunk.text).where(or_(*filters))):
        match = TABLE_ROW.fullmatch(location)
        if match:
            fragments[(document, match["table"] or "")][int(match["row"])][int(match["offset"] or 1)] = excerpt
    tables = {key: {number: row_cells(parts) for number, parts in rows.items()} for key, rows in fragments.items()}

    enriched = []
    for source, match in zip(citations, matches, strict=True):
        if not match:
            enriched.append(source)
            continue
        table, number = match["table"] or "", int(match["row"])
        key = (source["document_id"], table)
        rows = tables.get(key, {})
        context = {"table": table.strip() or "CSV", "row_number": number}
        cells = rows.get(number)
        if cells is not None:
            context["row_cells"] = cells
            if header := table_header(rows, number, cells):
                header_row, labels, inferred = header
                fields = [
                    {"column": index, "header": label, "value": value}
                    for index, (label, value) in enumerate(zip(labels, cells, strict=True), 1)
                ]
                for column, top, bottom in merges.get(key, ()):
                    if not (header_row < top < number <= bottom and column <= len(fields)):
                        continue
                    field = fields[column - 1]
                    anchor = rows.get(top)
                    if field["header"] and not field["value"] and anchor and column <= len(anchor) and anchor[column - 1]:
                        field.update(value=anchor[column - 1], merged_from_row=top)
                context.update(header_row=header_row, header_inferred=inferred, fields=fields)
        enriched.append({**source, "table_context": context})
    return enriched
