"""Split inside a source location. Offsets always refer to the parsed text."""
import re

from .embeddings import embed_passages

LIMIT = 800
HEADING = re.compile(r"(?m)^[ \t]*(?:#{1,6}\s+|第[一二三四五六七八九十百零〇\d]+[章节条]|[一二三四五六七八九十]+、)")
SENTENCE = re.compile(r"[。！？；!?]+[”’」）]*\s*|(?<=\.)\s+|\n(?=\s*[（(][一二三四五六七八九十\d]+[)）])")


def prose_offsets(text, semantic):
    """Prefer clause boundaries. For long prose choose the weakest adjacent BGE match."""
    headers = [m.start() for m in HEADING.finditer(text)]
    ends = [m.end() for m in SENTENCE.finditer(text)]
    start = 0
    while len(text) - start > (600 if semantic else LIMIT):
        end = min(start + LIMIT, len(text) - 150)
        choices = [i for i in headers if start + 240 <= i <= end]
        if choices:
            stop = min(choices, key=lambda i: abs(i - start - 420))
        else:
            choices = [i for i in ends if start + 240 <= i <= end]
            if semantic and len(choices) > 1:
                # Bound embedding work even for punctuation-heavy text.
                if len(choices) > 5:
                    choices = [choices[round(j * (len(choices) - 1) / 4)] for j in range(5)]
                windows = [part for i in choices for part in (text[i-96:i], text[i:i+96])]
                vectors = embed_passages(windows)
                scores = [sum(a * b for a, b in zip(left, right, strict=True))
                          for left, right in zip(vectors[::2], vectors[1::2], strict=True)]
                stop = choices[scores.index(min(scores))]
            elif choices:
                stop = choices[-1]
            elif len(text) - start <= LIMIT:
                break
            else:
                stop = start + LIMIT
        yield start, stop
        start = stop - 150 if not choices else stop
    yield start, len(text)


def split_part(location, raw, semantic):
    # Source rows and OCR already have their own boundaries and citation identifiers.
    if "OCR" in location or re.search(r"第\d+行", location):
        for offset in range(0, len(raw), 650):
            yield offset, raw[offset:offset + LIMIT]
        return
    # Keep Markdown tables together, including headers and alignment rows.
    boundaries = {0, len(raw)}
    for table in re.finditer(r"(?m)(?:^\|[^\n]*\|[ \t]*(?:\n|$))+", raw):
        boundaries.update(table.span())
    # Even a short page may contain unrelated legal provisions. Keep references
    # such as "第十条规定" inline unless a separator follows the article number.
    headings = r"(?m)^(?:#{1,6}[ \t]+|[ \t]*第[一二三四五六七八九十百零〇\d]+(?:[章节]|条(?=[ \t　\n：:])))"
    boundaries.update(m.start() for m in re.finditer(headings, raw))
    offsets = sorted(boundaries)
    for left, right in zip(offsets, offsets[1:]):
        text = raw[left:right]
        if not text.strip():
            continue
        if text.startswith("|"):
            yield left, text
            continue
        for start, stop in prose_offsets(text, semantic):
            yield left + start, text[start:stop]
