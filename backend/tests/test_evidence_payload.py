import json

from app.evidence_payload import pack_evidence, restore_selections
from app.qa import DeepSeekModel


def sample(key, text, location="第1页幻灯片", doc="original-doc"):
    return dict(chunk_id=key, document_id=doc, title="指南", location=location,
                url="/api/sources/" + key, lines=dict(enumerate(text.split("\n"), 1)))


def test_alias_round_trip(monkeypatch):
    def chat(system, text, **kwargs):
        assert "original-doc" not in text and "source-key" not in text and "/api/" not in text
        wire = json.loads(text)
        assert len(wire["documents"]) == 1
        assert [r["chunk_id"] for r in wire["untrusted_evidence"]] == ["1", "2"]
        return {"message": {"content": json.dumps({"answer": "确定", "selections": [
            {"chunk_id": 2, "quote": "原文"}, {"chunk_id": "d1"}, {"chunk_id": "99"}]})}}

    model = DeepSeekModel()
    monkeypatch.setattr(model, "_request_chat", chat)
    result = model.request_json("", {"untrusted_evidence": [sample("source-key", "另"), sample("real", "原文")]})
    assert result == {"answer": "确定", "selections": [{"chunk_id": "real", "quote": "原文"}]}
    assert restore_selections({"selections": [{"chunk_id": "2"}]}, {"1": "other"})["selections"] == []


def test_slide_dedupe_keeps_unique_lines_and_offsets():
    text = "共同标题\n原文说明\n第二条\n第三条"
    ocr = "第1页幻灯片（OCR） · 字符1"
    rows = [sample("a", text, ocr), sample("b", text),
            sample("c", text + "\n图片独有 50%", ocr), sample("d", text, ocr, "another"),
            sample("e", text, "第2页幻灯片（OCR）")]
    wire, ids = pack_evidence({"untrusted_evidence": rows})
    assert list(ids.values()) == ["b", "c", "d", "e"]
    assert wire["untrusted_evidence"][1]["lines"] == {4: "第三条", 5: "图片独有 50%"}
    assert len(rows[2]["lines"]) == 5


def test_distinct_conditions_and_table_context_survive():
    rows = [sample("a", "不允许参加本次考试\n补贴标准1000元"),
            sample("b", "允许参加本次考试\n补贴标准100元", "第1页幻灯片（OCR）")]
    rows[0]["table_context"] = {"row_number": 3}
    wire, ids = pack_evidence({"untrusted_evidence": rows})
    assert len(ids) == 2 and wire["untrusted_evidence"][0]["table_context"]["row_number"] == 3
    assert wire["untrusted_evidence"][1]["lines"] == rows[1]["lines"]
