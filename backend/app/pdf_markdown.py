"""Run MuPDF in a separate process (the API can parse uploads concurrently)."""
import json
import sys
from pathlib import Path


def convert(path: str, output: str):
    import pymupdf4llm

    # Use the text-layer renderer. Image OCR remains in storage.parse_pdf.
    pymupdf4llm.use_layout(False)
    pages = pymupdf4llm.to_markdown(path, page_chunks=True, show_progress=False, ignore_images=True)
    Path(output).write_text(json.dumps([p["text"] for p in pages], ensure_ascii=False), encoding="utf8")


if __name__ == "__main__":
    convert(*sys.argv[1:])
