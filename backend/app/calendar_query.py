"""Look up dated rows of the verified calendar, retaining the original weekly source."""

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import defer

from .models import Chunk, Document
from .retrieval import citation

DAY = re.compile(r"(20\d\d)年(\d{1,2})月(\d{1,2})日 星期[一二三四五六日](?:（校历标记：([^）]+)）)?")
WEEK = re.compile(r"第([0-9一二三四五六七八九十两]+)周")
TERM = re.compile(r"第一学期|第二学期|秋季学期|春季学期")
SCHOOL_YEAR = re.compile(r"(20\d\d)\s*[-至—~]\s*(20\d\d)学年")
MONTH_DAY = re.compile(r"(\d{1,2})月(\d{1,2})[号日]?")
WEEKDAY = re.compile(r"(?:星期|礼拜|(?<!第)周)([一二三四五六日天])")
DAYS = "一二三四五六日"
OTHER = re.compile(
    r"考试|报到|军训|宿舍|报名|申请|截止|奖学金|请假|课程表|上什么课|调休|补课|返校|值班|竞赛|实习|征兵"
)
ALIASES = {"五一": "劳动节", "十一国庆": "国庆节", "三八": "妇女节", "六一": "儿童节"}


def number(text):
    if text.isdigit():
        return int(text)
    digits = "零一二三四五六七八九"
    left, sep, right = text.replace("两", "二").partition("十")
    if not sep:
        return digits.find(left) if len(left) == 1 else -1
    if len(left) > 1 or len(right) > 1 or right not in digits:
        return -1
    return (digits.find(left) if left else 1) * 10 + digits.find(right)


def fmt(day):
    return f"{day.year}年{day.month}月{day.day}日星期{DAYS[day.weekday()]}"


def calendar_rows(db):
    rows = db.execute(
        select(Chunk, Document)
        .options(defer(Chunk.vector))
        .join(Document)
        .where(
            Document.status == "published",
            Document.parse_status == "ready",
            Chunk.location.contains(" · 校历结构化 · "),
            Chunk.location.like("% 20__-__-__"),
        )
    )
    for chunk, doc in rows:
        year = SCHOOL_YEAR.search(chunk.text)
        if not year:
            continue
        dates = {date(*map(int, m.groups()[:3])): m[4] for m in DAY.finditer(chunk.text)}
        if dates:
            label = chunk.location.split(" · ")[-1].rsplit(" ", 1)[0]
            yield year, label, dates, chunk, doc


def clarify(message):
    return dict(status="needs_clarification", content=message, citations=[])


def calendar_lookup(db, text, context, *, today=None):
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    q = re.sub(r"\s+", "", text)
    q = re.sub(r"第([0-9一二三四五六七八九十两]+)(?:个)?礼拜", r"第\1周", q)
    if WEEK.search(q):
        q = re.sub(r"(春季|秋季)开[学课](?:后|的)?", r"\1学期", q)
        q = re.sub(r"(?<=周)(?:的)?(?:头|第一)天", "星期一", q)
    if OTHER.search(q) or re.search(
        r"上课吗|上不上课|要上课|上课时间|活动|比赛|讲座|考研|开会|作业|图书馆|允许|怎么|为什么|天气|新闻|历史|起源",
        q,
    ):
        return None
    if re.search("那一?[周天]", q) and not (MONTH_DAY.search(q) or WEEK.search(q)):
        if not context.get("history"):
            return None
        for turn in reversed(context.get("history", [])):
            if turn["role"] != "assistant":
                continue
            previous = turn["content"]
            if "校历" not in previous and "教学周" not in previous:
                return None
            found = re.findall(r"(20\d{2}年\d+月\d+日)", previous)
            if not found:
                return None
            if re.search("那一?周", q):
                q = found[0] + "所在周" + q
            elif len(set(found)) == 1:
                q = found[0] + q
            else:
                return clarify("请告诉我你指的是哪一天。")
            break
    q = re.sub(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)", r"\1年\2月\3日", q)
    for alias, name in ALIASES.items():
        if q.startswith(alias) and not q.startswith(alias + name):
            q = name + q[len(alias) :]
    if not re.search(
        r"第.+?周|星期|几周|周几|几号|哪天|哪一天|几月|节日|什么节|什么.*节|标记|校历|周[一二三四五六日天]|放假吗|还有几天|还有多少天",
        q,
    ):
        return None
    if re.search(r"有哪些假期|寒暑假|哪些节假日|放假安排", q):
        return None
    school = SCHOOL_YEAR.search(q)
    year_text = re.search(r"(20\d\d)年", SCHOOL_YEAR.sub("", q))
    year = int(year_text[1]) if year_text else None
    if year is None and not school:
        relative_year = re.search("去年|今年|明年", q)
        if relative_year:
            year = today.year + {"去年": -1, "今年": 0, "明年": 1}[relative_year[0]]
        elif MONTH_DAY.search(q) and not WEEK.search(q):
            year = context.get("selected_year")
    term = TERM.search(q)
    semester = ("第一学期" if term[0] in ("第一学期", "秋季学期") else "第二学期") if term else None
    requested = WEEK.search(q)
    week = number(requested[1]) if requested else None
    weekday = WEEKDAY.search(q)
    md = MONTH_DAY.search(q)
    relative = re.search("今天|明天|昨天|后天|这周|本周|下周|上周", q)
    countdown = re.search(r"(?:离|距).*?(寒假|暑假).*?还有(?:几|多少)天", q)
    if len(MONTH_DAY.findall(q)) > 1 or len(WEEK.findall(q)) > 1 or len(TERM.findall(q)) > 1:
        return None
    if (
        relative
        and not md
        and not re.search(r"第几周|第多少周|几号|星期|周几|节|标记|几月|哪天|日历|校历|哪几天", q)
    ):
        return None
    if not (md or relative or requested or countdown or re.search("节|元旦|除夕", q)):
        return None
    target = None
    if relative and not md and not countdown:
        delta = {"昨天": -1, "今天": 0, "明天": 1, "后天": 2, "上周": -7, "下周": 7}
        target = today + timedelta(days=delta.get(relative[0], 0))
    specific = md or (relative and not relative[0].endswith("周"))
    candidates = []
    available = False
    for academic, label, days, chunk, doc in calendar_rows(db):
        if school and school.groups() != academic.groups():
            continue
        if not school and not year and not target and str(context["business_year"]) not in academic.groups():
            continue
        if year and not any(d.year == year for d in days):
            continue
        available = True
        if semester and not label.startswith(semester):
            continue
        if week is not None and not label.endswith(f"教学周第{week}周"):
            continue
        if countdown:
            if label == countdown[1]:
                candidates.append((min(days), label, days, chunk, doc))
            continue
        named = [d for d, mark in days.items() if mark and mark in q]
        if not (requested or md or target or named):
            continue
        if target and target not in days:
            continue
        if md:
            matches = [d for d in days if (d.month, d.day) == tuple(map(int, md.groups()))]
            if not matches:
                continue
            chosen = matches[0]
        elif target and specific:
            chosen = target
        elif weekday:
            chosen = next(
                (d for d in days if d.weekday() == DAYS.index(weekday[1].replace("天", "日"))), None
            )
            if chosen is None:
                continue
        elif named and not requested:
            chosen = named[0]
        else:
            chosen = None
        if year and year not in {d.year for d in ([chosen] if chosen else days)}:
            continue
        candidates.append((chosen, label, days, chunk, doc))
    if countdown and candidates:
        # A weekly row inside a vacation is not necessarily its first day.
        starts = {}
        for row in candidates:
            starts.setdefault(row[4].id, []).append(row)
        candidates = [min(group, key=lambda row: row[0]) for group in starts.values()]
        candidates = [row for row in candidates if row[0] >= today]
    if countdown and candidates:
        first = min(row[0] for row in candidates)
        candidates = [row for row in candidates if row[0] == first]
    if not candidates:
        if available and requested and semester and (md or weekday or "节" in q):
            return clarify("校历中没有找到符合这些条件的教学周，请核对学年、学期、周次和日期。")
        return None
    if len(candidates) > 1 and not school and not year:
        current = [
            row
            for row in candidates
            if SCHOOL_YEAR.search(row[3].text)[1] == str(today.year if today.month >= 9 else today.year - 1)
        ]
        if len(current) == 1:
            candidates = current
    if len(candidates) > 1:
        return clarify("请补充学年和学期，以便确定对应的校历记录。")
    chosen, label, days, chunk, doc = candidates[0]
    if chosen and weekday and chosen.weekday() != DAYS.index(weekday[1].replace("天", "日")):
        return clarify(f"校历中{fmt(chosen)}，与提问中的星期不符。请确认要查哪一天。")
    sources = [citation(chunk, doc)]
    if countdown:
        content = f"按校历，{label}从{fmt(chosen)}开始，距今天还有{(chosen - today).days}天。"
    elif chosen and "所在周" not in q:
        mark = days[chosen]
        content = f"校历中，{fmt(chosen)}属于{label}。"
        if mark:
            content += f"当天标记为{mark}。"
        elif re.search("节|标记", q):
            content += "校历未标注当天的节日。"
    else:
        content = f"校历中，{label}为{fmt(min(days))}至{fmt(max(days))}。"
        marks = [f"{fmt(d)}是{m}" for d, m in days.items() if m]
        if marks and "所在周" in q and re.search("节|标记", q):
            content = f"校历中，{label}：" + "；".join(marks) + "。"
        elif marks and re.search("节|标记|元旦|除夕", q):
            content += "；".join(marks) + "。"
        elif re.search("节|标记", q):
            content += "校历未标注本周的节日。"
    if "放假" in q and not countdown:
        note = db.scalar(
            select(Chunk).where(
                Chunk.document_id == doc.id, Chunk.location.endswith(" · 校历结构化 · 节假日安排说明")
            )
        )
        if note:
            sources.append(citation(note, doc))
        content += "节日标记不能确定实际放假安排，请以学校通知为准。"
    return dict(status="answered", content=content, citations=sources, _compose=True)


class CalendarRequest(BaseModel):
    """Validated parameters from the conversation router."""

    model_config = ConfigDict(extra="forbid")
    academic_year: str | None = Field(default=None, pattern=r"^20\d{2}-20\d{2}$")
    year: Annotated[int, Field(strict=True, ge=2000, le=2099)] | None = None
    semester: Literal[1, 2] | None = None
    week: Annotated[int, Field(strict=True, ge=1, le=53)] | None = None
    weekday: Annotated[int, Field(strict=True, ge=1, le=7)] | None = None
    date: str | None = Field(default=None, pattern=r"^20\d{2}-\d{2}-\d{2}$")
    month: Annotated[int, Field(strict=True, ge=1, le=12)] | None = None
    day: Annotated[int, Field(strict=True, ge=1, le=31)] | None = None
    relative: (
        Literal["今天", "明天", "昨天", "后天", "这周", "下周", "上周", "今年", "明年", "去年"] | None
    ) = None
    vacation: Literal["寒假", "暑假", "夏季学期"] | None = None
    festival: str | None = Field(default=None, min_length=1, max_length=12, pattern=r"^[一-龥]+$")
    requested: list[
        Literal[
            "date",
            "weekday",
            "week_number",
            "week_range",
            "festival",
            "vacation_range",
            "duration",
            "day_off",
            "class_start",
        ]
    ] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_date(self):
        if self.academic_year:
            start, end = map(int, self.academic_year.split("-"))
            if end != start + 1:
                raise ValueError("invalid academic year")
        if (self.month is None) != (self.day is None):
            raise ValueError("month and day must be supplied together")
        if self.date:
            parsed = date.fromisoformat(self.date)
            if self.year not in (None, parsed.year) or (
                self.month is not None and (self.month, self.day) != (parsed.month, parsed.day)
            ):
                raise ValueError("conflicting dates")
        elif self.month is not None:
            date(self.year or 2000, self.month, self.day)
        return self

    def lookup_text(self):
        """Use the same validated date resolution as direct calls."""
        parts = []
        if self.academic_year:
            parts.append(self.academic_year + "学年")
        if self.date:
            parts.append(self.date)
        else:
            if self.year:
                parts.append(f"{self.year}年")
            if self.month:
                parts.append(f"{self.month}月{self.day}日")
        if self.relative:
            parts.append(self.relative)
        if self.semester:
            parts.append(f"第{DAYS[self.semester - 1]}学期")
        if self.week:
            parts.append(f"第{self.week}周")
        if self.weekday:
            parts.append(f"星期{DAYS[self.weekday - 1]}")
        if self.vacation:
            parts.append(self.vacation)
        if self.festival:
            parts.append(self.festival)
        targets = {
            "date": "哪一天",
            "weekday": "星期几",
            "week_number": "第几周",
            "week_range": "哪几天",
            "festival": "什么节日",
            "vacation_range": "起止日期",
            "duration": "多少天",
            "day_off": "放假吗",
            "class_start": "什么时候开课",
        }
        return "校历" + "".join(parts) + "、".join(targets[key] for key in dict.fromkeys(self.requested))
