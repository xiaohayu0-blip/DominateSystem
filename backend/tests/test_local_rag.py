import time
from types import SimpleNamespace

from app import chunking, multi_query, storage


def test_real_pdf_with_page_locations(tmp_path):
    import pymupdf

    path = tmp_path / "test.pdf"
    with pymupdf.open() as doc:
        for i in (1, 2):
            doc.new_page().insert_text((60, 80), f"Rule {i}")
        doc.save(path)
    pages = storage.pdf_markdown(path, 2, time.monotonic() + 60)
    assert len(pages) == 2
    assert "Rule 1" in pages[0] and "Rule 2" in pages[1]
    assert storage.pdf_markdown(path, 1, time.monotonic() - 1) == []
    assert [x for x, _ in storage.parse_file(path)[0]] == ["第1页", "第2页"]


def test_page_fallback_preserves_policy_values():
    raw = "不超过10%，且排名前5。"
    for invalid in ("", "超过10%，且排名前5。", "不超过10，且排名前5。", "不超过15%，且排名前5。"):
        assert storage.page_text(raw, invalid) == raw
    assert storage.page_text("", "image") == ""
    assert storage.page_text(raw, "## " + raw) == "## " + raw


def test_boundaries_and_offsets():
    body = "# 第一章\n" + "甲" * 400 + "\n第二条 " + "乙" * 490
    table = "|班级|姓名|\n|---|---|\n|一班|甲|\n"
    raw = body + "\n" + table + "# 下一章\n正文"
    parts = list(chunking.split_part("第1页", raw, True))
    assert "".join(t for _, t in parts) == raw
    assert any(t.startswith("第二条") for _, t in parts)
    assert any(t == table for _, t in parts)
    assert all(raw.startswith(t, i) for i, t in parts)
    assert list(chunking.split_part("第3行", body, True)) == [(0, body[:800]), (650, body[650:])]


def test_semantic_split_prefers_topic_change(monkeypatch):
    raw = ("甲" * 179 + "。") * 3 + ("乙" * 179 + "。") * 3
    monkeypatch.setattr(chunking, "embed_passages",
                        lambda parts: [[1, 0] if "甲" in part else [0, 1] for part in parts])
    assert list(chunking.prose_offsets(raw, True)) == [(0, 540), (540, 1080)]
    assert list(chunking.prose_offsets("字" * 1200, False)) == [(0, 800), (650, 1200)]


def test_multi_query_keeps_conditions_and_deduplicates():
    original = [(SimpleNamespace(id="1"), None)]
    extra = [(SimpleNamespace(id="2"), None)]
    calls = []

    def lookup(query):
        calls.append(query)
        return original + extra, ""

    result = multi_query.augment("请问2025级不参评能拿多少钱？", original, lookup, 3)
    assert len(calls) == 2 and all("2025级不参评" in q for q in calls)
    assert result == original + extra
    assert multi_query.augment("申请", original, lookup, 3) == original
    assert len(calls) == 2
    assert multi_query.augment("多少钱", original, lambda q: (extra, "needs_clarification"), 3) == original
    assert multi_query.augment("多少钱", original, lambda q: 1 / 0, 3) == original


def test_query_expansion_only_runs_on_weak_ordinary_search(monkeypatch):
    from app import retrieval
    from app.config import settings
    from app.db import SessionLocal
    from app.models import Document

    monkeypatch.setattr(settings(), "embedding_mode", "bge")
    axis = [1.0] + [0.0] * 511
    monkeypatch.setattr(retrieval, "embed_query", lambda q: axis)
    monkeypatch.setattr(retrieval, "embed_passages", lambda texts, **kw: [axis] * len(texts))
    calls = []

    def track(q, primary, lookup, limit):
        calls.append(q)
        return primary

    monkeypatch.setattr(multi_query, "augment", track)
    ctx = {"business_year": 2026, "_vocabulary_rules": []}
    with SessionLocal() as db:
        for q in ("申请要交什么？", "什么时候放寒假？", "班主任找谁？"):
            retrieval.retriever.search(db, q, ctx)
        assert calls == ["申请要交什么？"]
        doc = Document(title="申请材料", status="published")
        db.add(doc)
        db.flush()
        retrieval.build_chunks(db, doc, [("第1段", "申请要交什么？")])
        assert retrieval.retriever.search(db, calls[0], ctx)[0]
        assert len(calls) == 1


def test_reindex_does_not_replace_curated_supplements():
    from app.db import SessionLocal
    from app.models import Chunk, Document
    from app.retrieval import build_chunks

    with SessionLocal() as db:
        doc = Document(title="测试手册")
        db.add(doc)
        db.flush()
        supplemental = Chunk(document_id=doc.id, location="第1页 · 计分结构化 · 等级", text="人工核实")
        db.add(supplemental)
        db.flush()
        for body in ("初版", "新版"):
            build_chunks(db, doc, [("第1页", body)])
        assert sorted(c.text for c in db.query(Chunk).filter_by(document_id=doc.id)) == ["人工核实", "新版"]


def test_short_policy_page_keeps_independent_articles_separate():
    raw = "学院复核后公示 5 天。\n第二十条 程序要求。\n第二十一条 综合评价是奖学金评定依据。"
    pieces = list(chunking.split_part("第160页", raw, True))
    assert len(pieces) == 3
    assert all(not ("公示" in text and "奖学金" in text) for _, text in pieces)
    assert "".join(text for _, text in pieces) == raw
