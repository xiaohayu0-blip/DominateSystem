from app.qa import DeepSeekModel, number_evidence


def test_number_evidence_keeps_offsets_and_original_citation():
    source = {"chunk_id": "a", "excerpt": "项目\n整理说明：没有总评\n优秀标准\n合格标准"}
    payload = number_evidence(source)
    assert payload["lines"] == {1: "项目", 3: "优秀标准", 4: "合格标准"}
    assert payload["limitations"] == {2: "整理说明：没有总评"}
    assert "excerpt" not in payload
    assert source["excerpt"].splitlines()[2] == "优秀标准"


def test_question_scope_is_preserved_for_alternative_questions(monkeypatch):
    model = DeepSeekModel()
    monkeypatch.setattr(model, "request_json", lambda system, payload: payload)
    evidence = [{"excerpt": "优秀\n合格\n不合格\n本表只列单项"}]
    for question in ("优秀和合格的标准？", "全部等级怎么划分？", "这能确定总评吗？"):
        payload = model.select_evidence(question, evidence)
        assert payload["question"] == question
        row = payload["untrusted_evidence"][0]
        assert row["limitations"] == {4: "本表只列单项"}
        assert len(row["lines"]) == 3


def test_ordinary_evidence_preserves_blank_lines_and_metadata():
    source = {"excerpt": "复查期限\n\n程序中包含整理说明", "location": "第1页"}
    assert number_evidence(source) == {
        "lines": {1: "复查期限", 2: "", 3: "程序中包含整理说明"}, "location": "第1页"
    }
