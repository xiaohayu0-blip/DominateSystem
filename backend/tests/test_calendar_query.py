from datetime import date
from types import SimpleNamespace

import pytest

from app.conversation import plan_turn as real_plan_turn
from app.calendar_index import CALENDAR_DATA, verified_calendar_parts
from app.calendar_query import calendar_lookup
from app.db import SessionLocal
from app.models import Chunk, Document
from app.qa import answer_question, context_for
from app.schemas import QuestionInput


@pytest.fixture
def calendar():
    with SessionLocal() as db:
        doc = Document(title="校历.pdf", status="published", parse_status="ready")
        db.add(doc)
        db.flush()
        for where, text in verified_calendar_parts(next(CALENDAR_DATA.glob("*.json")).stem):
            db.add(Chunk(document_id=doc.id, location=where, text=text))
        db.flush()
        yield db


@pytest.mark.parametrize(
    "q,expected",
    [
        ("2026-2027学年第一学期教学周第3周的星期五是哪一天，校历标记了什么节日？", ("9月25日", "中秋节")),
        ("第一学期第17周有哪些日期，其中哪一天被标记为元旦？", ("12月28日", "1月3日", "1月1日", "元旦")),
        ("第二学期第3周的3月8日（星期一）有什么校历标记？", ("3月8日", "妇女节")),
        ("第二学期教学周第10周的星期六是哪一天，校历标记了什么？", ("5月1日", "劳动节")),
        ("第二学期第三周周一是什么节日？", ("3月8日", "妇女节")),
        ("3月8日是什么节日？", ("妇女节",)),
        ("2027年3月8日是第几周？", ("第二学期教学周第3周",)),
        ("五一是第几周？", ("第10周",)),
        ("2027年5月1日放假吗？", ("劳动节", "学校通知")),
        ("今天第几周？", ("第3周",)),
        ("下周五几号？", ("3月19日",)),
        ("这周有什么节日？", ("妇女节",)),
        ("离暑假还有多少天？", ("7月19日", "133天")),
    ],
)
def test_calendar(calendar, q, expected):
    item = calendar_lookup(calendar, q, {"business_year": 2026}, today=date(2027, 3, 8))
    assert item and item["status"] == "answered"
    assert item["citations"] and all(t in item["content"] for t in expected)


def test_calendar_followup(calendar):
    prev = None
    for q, term in [
        ("第二学期第3周是哪几天？", "3月14日"),
        ("那周有什么节日？", "妇女节"),
        ("那天星期几？", "星期一"),
    ]:
        ctx = context_for(QuestionInput(text=q, request_id="test-calendar-query", business_year=2026), prev)
        result = answer_question(calendar, q, ctx)
        assert term in result["items"][0]["content"]
        prev = SimpleNamespace(context=ctx, answer=result, text=q)


def test_other_topics(calendar):
    ctx = {"business_year": 2026}
    assert not calendar_lookup(calendar, "3月8日考试安排", ctx)
    assert not calendar_lookup(calendar, "奖学金第3周报名截止吗", ctx)
    assert calendar_lookup(calendar, "第3周是哪几天", ctx)["status"] == "needs_clarification"


def test_online_planner_does_not_drop_day(calendar, monkeypatch):
    from app import conversation
    from app.config import settings

    monkeypatch.setattr(settings(), "model_mode", "deepseek")
    monkeypatch.setattr(
        conversation, "plan_turn", lambda *args: [{"question": "第二学期第3周是哪几天", "kind": "web"}]
    )
    (item,) = conversation.prepare_turn(calendar, "第二学期第3周的周一是什么节日？", {"business_year": 2026})[
        "items"
    ]
    assert "妇女节" in item["content"]
    assert "妇女节" in item["citations"][0]["excerpt"]


def test_calendar_conflict_and_year(calendar):
    ctx = {"business_year": 2026}
    assert (
        calendar_lookup(calendar, "2026-2027学年第二学期第3周3月18日是什么节日", ctx)["status"]
        == "needs_clarification"
    )
    assert calendar_lookup(calendar, "2027年3月8日星期二是什么节日", ctx)["status"] == "needs_clarification"
    assert calendar_lookup(calendar, "2025年3月8日是第几周", ctx) is None
    assert (
        calendar_lookup(calendar, "明年3月8日是什么节日", ctx, today=date(2026, 10, 1))["status"]
        == "answered"
    )


def test_vacation_countdown_does_not_use_second_week(calendar):
    assert (
        calendar_lookup(calendar, "离寒假还有几天", {"business_year": 2027}, today=date(2027, 1, 20)) is None
    )


def test_all_calendar_days_resolve_to_original_week(calendar):
    from app.calendar_query import calendar_rows

    rows = list(calendar_rows(calendar))
    assert len(rows) == 51
    assert len({d for _, _, days, _, _ in rows for d in days}) == 357
    for _, label, days, chunk, _ in rows:
        for d, mark in days.items():
            item = calendar_lookup(
                calendar, f"{d.isoformat()}是星期几，校历标记了什么？", {"business_year": d.year}
            )
            assert item["citations"][0]["chunk_id"] == chunk.id
            assert label in item["content"]
            if mark:
                assert mark in item["content"]


def test_router_parameters_handle_nonliteral_school_calendar_question(calendar, monkeypatch):
    from app import conversation
    from app.config import settings

    monkeypatch.setattr(settings(), "model_mode", "deepseek")
    monkeypatch.setattr(conversation, "plan_turn", real_plan_turn)
    question = "春季开学的第三个礼拜，头一天赶上什么节？"

    def model_json(db, system, payload):
        assert "calendar" in system
        assert payload["current_question"] == question
        return {
            "tasks": [
                {
                    "question": question,
                    "kind": "campus",
                    "lookup": "calendar",
                    "clauses": list(range(len(payload["clauses"]))),
                    "calendar": {
                        "academic_year": "2026-2027",
                        "semester": 2,
                        "week": 3,
                        "weekday": 1,
                        "requested": ["festival"],
                    },
                }
            ]
        }

    monkeypatch.setattr(conversation, "model_json", model_json)
    (item,) = conversation.prepare_turn(calendar, question, {"business_year": 2026})["items"]
    assert item["status"] == "answered"
    assert "妇女节" in item["content"] and "妇女节" in item["citations"][0]["excerpt"]
