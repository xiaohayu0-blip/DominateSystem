"""Compact only the model wire representation. Original records stay local."""
import re
from collections import defaultdict

SLIDE = re.compile(r"^第(\d+)页幻灯片(（OCR）)?(?: · 字符\d+)?$")
DOC_FIELDS = ("title", "publisher", "version", "business_year", "admission_year",
              "effective_from", "effective_to", "material_mode", "policy_audience",
              "policy_applicability")


def clean_line(text):
    # Preserve numeric boundaries, punctuation, signs, and letter spacing.
    return re.sub(r"(?<![A-Za-z0-9])\s+|\s+(?![A-Za-z0-9])", "", text.strip())


def repeated(text, original):
    if text in original:
        return True
    if len(text) < 6:
        return False
    # A substring can invert a restriction or change a numeric threshold.
    pattern = re.compile(r"(?<![不无未非禁勿免否负+<>≤≥.0-9-])" + re.escape(text) + r"(?![0-9])")
    return any(pattern.search(part) for part in original)


def distinct_slides(rows):
    native = defaultdict(list)
    for row in rows:
        match = SLIDE.fullmatch(row.get("location") or "")
        if match and not match[2] and row.get("document_id"):
            native[row["document_id"], match[1]].extend(
                clean_line(line) for line in row["lines"].values() if line.strip()
            )

    for row in rows:
        match = SLIDE.fullmatch(row.get("location") or "")
        if not match or not match[2]:
            yield row
            continue
        original = native.get((row.get("document_id"), match[1]))
        if not original or row.get("limitations") or row.get("table_context"):
            yield row
            continue
        lines = row["lines"]
        unique = set()
        for index, line in lines.items():
            text = clean_line(line)
            if text and not repeated(text, original):
                unique.add(index)
        if unique:
            # Retain adjacent context for OCR-only values and preserve their real offsets.
            yield {**row, "lines": {k: v for k, v in lines.items()
                                    if {k - 1, k, k + 1} & unique}}


def pack_evidence(payload):
    documents, aliases, keys, items = {}, {}, {}, []
    for row in distinct_slides(payload["untrusted_evidence"]):
        meta = {k: row[k] for k in DOC_FIELDS if row.get(k) is not None}
        key = (row.get("document_id"), tuple(meta.items()))
        if key not in keys:
            keys[key] = f"d{len(keys) + 1}"
            documents[keys[key]] = meta
        alias = str(len(items) + 1)
        aliases[alias] = row["chunk_id"]
        item = {"chunk_id": alias, "doc": keys[key]}
        item.update((k, v) for k, v in row.items()
                    if k not in DOC_FIELDS and k not in ("chunk_id", "document_id", "url"))
        items.append(item)
    return {**payload, "documents": documents, "untrusted_evidence": items}, aliases


def restore_selections(result, aliases):
    if not isinstance(result, dict) or not isinstance(result.get("selections"), list):
        return result
    selected = []
    for item in result["selections"]:
        if isinstance(item, dict) and str(item.get("chunk_id")) in aliases:
            selected.append({**item, "chunk_id": aliases[str(item["chunk_id"])]})
    return {**result, "selections": selected}
