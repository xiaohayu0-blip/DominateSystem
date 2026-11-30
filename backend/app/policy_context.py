"""Keep policy scope and lookup context without changing the shared retriever."""
import re

from sqlalchemy import or_, select

from .competition import competition_level_evidence
from .models import Chunk, Document
from .retrieval import CLASS_NUMBER, retriever

COMPATIBLE_ALIASES = {
    r"国励(?:奖学金|奖)?": "国家励志奖学金",
    r"国奖": "国家奖学金",
    r"舍涨": "寝室长",
    r"找人替考|让别人替考": "请他人代替自己考试",
    r"替考": "代替他人考试",
    r"书(?:弄|搞)?丢(?:了)?|丢了书": "丢失书刊",
    r"升不上级|不能升级": "不予升级",
}
SAFETY_ANCHORS = re.compile(r"刷单|出租.{0,4}账号|出借银行卡|银行卡过账")
ACTIVITY_ANCHORS = re.compile(r"晚点名|班会|早操|军训|体测|实习|迎新|缓考")
ATTENDANCE_ACTION = re.compile(r"请假|报备|缺席|参加不了|赶不上|去不了")
LEAVE_DETAIL = re.compile(r"审批|批准|签字|谁签|找谁|销假|续假")
CLASS_TEACHER = re.compile(
    rf"(?:班级|(?:我(?:们)?|本|这个|那个)班|{CLASS_NUMBER.pattern}|\d{{5,8}}班?)"
    r"(?:的)?(?:哪位|哪个|哪一个)?老师|(?:忘(?:了|记了?)|不记得|不知道)班号"
)
ROSTER_ROLE = r"(?:班主任|辅导员|(?<!教)导员)"
ROSTER_TARGET = re.compile(
    rf"{ROSTER_ROLE}(?:的)?(?:是谁|是哪|叫什么|姓名|名字|职称|没写|没填|没有填|未填|未登记|空白)|"
    rf"(?:谁是|哪位是|哪个是|谁当|哪位|哪个|哪些|查(?:一下)?|找){ROSTER_ROLE}|"
    rf"{ROSTER_ROLE}[？?。！!\s]*$"
)
EXAM_ABSENCE = re.compile(r"补考|缓考|缺考|延期考试")
POSITION_ROLE = re.compile(r"副班长|班长|团支部书记|团支书")
POSITION_SCORE = re.compile(r"加\d+(?:\.\d+)?(?:[-‐－–—~～至]\d+(?:\.\d+)?)?分|\d+(?:\.\d+)?(?:[-‐－–—~～至]\d+(?:\.\d+)?)?分[/／](?:学期|学年)")
NATIONAL_AWARD_OVERVIEW = re.compile(
    r"(?:(?:请问|想问|我想问)\s*)?(?:(?:20\d{2}年(?:度)?|今年|去年|本科生|管理学院)\s*)*"
    r"国家(?:级)?奖学金(?:的)?(?:评选|评审)?(?:的)?"
    r"(?P<review>怎么评|怎样评|如何评|怎么打分|如何打分|评分标准(?:是什么)?)?"
    r"(?P<rules>规矩(?:是什么)?|规则(?:是什么)?|条件(?:是什么)?|要求(?:是什么)?)?"
    r"[呀啊呢吗？?。！!\s]*"
)
AWARD_PROCEDURE_STEP = re.compile(r"^(?:\d+[.、．)]\s*)?(?:政策宣讲|本人申请|学生申请|学院初评|公示报送|学校审定)")
AWARD_SCORE_ROW = re.compile(r"^(?:智育(?:成绩)?排名|综测(?:成绩)?排名|综合测评(?:成绩)?排名|创新能力)(?:[（(]|$)")


def roster_lookup_question(query, lookup=None):
    if lookup not in (None, "roster"):
        return False
    class_role = re.search(ROSTER_ROLE, query) if lookup == "roster" else ROSTER_TARGET.search(query)
    return ((class_role or "老师" in query and CLASS_TEACHER.search(query))
            and re.search(r"谁|哪位|哪个|名字|班号|查|职称", query)
            and not re.search(r"职责|负责什么|做什么|哪类|管理办法", query))


def policy_query(text):
    for pattern, replacement in COMPATIBLE_ALIASES.items():
        text = re.sub(pattern, replacement, text)
    return text


def position_score_roles(query):
    if not re.search(r"加[^，。；？?]{0,6}分|计分|得分|积几分", query):
        return set()
    return {role.replace("团支部书记", "团支书") for role in POSITION_ROLE.findall(query)}


def national_award_overview(query):
    match = NATIONAL_AWARD_OVERVIEW.fullmatch(policy_query(query).strip())
    if match:
        return "review" if match["review"] else "rules" if match["rules"] else None
    return None


def clarification_for(query):
    if re.fullmatch(r"我能评上吗[，,]?帮(?:我)?看看(?:呗|吗)?[？?。]*", query):
        return "请补充具体评选事项、年级及相关条件，才能核对你是否符合要求。"
    if re.fullmatch(r"(?:那个|这个).{0,12}(?:能不能|可以).{0,6}补.{0,5}", query):
        return "请先说明具体事项、要补交或补办的内容，以及对应期限。"
    if re.search(r"找哪个班主任", query) and re.search(r"想问点事|有点事|想问事", query):
        return "请补充具体咨询事项。学业、考研就业可找专业成长班主任，日常管理事务可找日常管理班主任。"
    return ""


def scope_context(db, evidence):
    documents = {doc.id for _, doc in evidence if "奖学金" in doc.title}
    if not documents:
        return []
    rows = db.execute(select(Chunk, Document).join(Document).where(
        Document.id.in_(documents))).all()
    result = []
    for chunk, doc in rows:
        if not re.search(r"评定范围|评定对象|适用范围", chunk.text):
            continue
        if len(chunk.text) > 100:
            result.append((chunk, doc))
            continue
        position = re.match(r"第(\d+)段", chunk.location)
        if position:
            following = [(other, d) for other, d in rows if d.id == doc.id
                         and re.match(rf"第{int(position[1]) + 1}段(?: |$)", other.location)]
            result.extend(following)
    return result


def published_chunks(db, *conditions):
    return db.execute(select(Chunk, Document).join(Document).where(
        Document.status == "published", Document.parse_status == "ready", *conditions,
    ).order_by(Document.id, Chunk.location)).all()


def leave_rule_evidence(db, query):
    if ACTIVITY_ANCHORS.search(query) or not LEAVE_DETAIL.search(query) or not re.search(r"请.{0,20}假|销假|续假", query):
        return []
    rows = published_chunks(db, or_(Document.title.contains("学生手册"), Document.title.contains("请假")),
                            or_(Chunk.text.contains("请假"), Chunk.text.contains("销假"), Chunk.text.contains("续假")))
    result = []
    for chunk, doc in rows:
        compact = re.sub(r"\s+", "", chunk.text)
        tier = ("请假" in compact and "批准" in compact
                and re.search(r"\d+(?:天|周)|[一二三四五六七八九十]+(?:天|周)|审批权限", compact))
        returning = (re.search(r"销假|续假|返校|回来", query)
                     and re.search(r"(?:返校|第.条|到期).{0,100}(?:销假|续假)", compact))
        if tier or returning:
            result.append((chunk, doc))
    return result


def position_score_evidence(db, query):
    roles = position_score_roles(query)
    if not roles:
        return []
    rows = published_chunks(db, or_(Document.title.contains("学生手册"),
                                    Document.title.contains("综合评价"),
                                    Document.title.contains("综合测评"),
                                    Document.title.contains("综合素质评价")))
    return [(chunk, doc) for chunk, doc in rows if any(
        POSITION_SCORE.search(part) and roles.intersection(POSITION_ROLE.findall(part.replace("团支部书记", "团支书")))
        for part in re.split(r"[；;。]", re.sub(r"\s+", "", chunk.text))
    )]


def national_award_overview_evidence(db, overview):
    rows = published_chunks(db, Document.title.contains("国家奖学金"))
    evidence = []
    for chunk, doc in rows:
        compact = re.sub(r"\s+", "", chunk.text)
        if re.search(r"研究生|硕士|博士", doc.title):
            continue
        if re.search(r"评选办法|评审办法|评审细则", doc.title) and (
                re.search(r"(?:大二|二年级).{0,20}(?:优秀|本科生)", compact)
                or ("智育" in compact and re.search(r"综测|综合测评|综合素质评价", compact)
                    and re.search(r"排名|名次", compact) and "不及格" in compact)
                or AWARD_PROCEDURE_STEP.match(compact)):
            evidence.append((chunk, doc))
        if overview == "review" and "打分表" in doc.title and chunk.location.startswith("工作表") and any(
                AWARD_SCORE_ROW.match(cell) for cell in compact.split("|")[:5]):
            evidence.append((chunk, doc))
    return evidence


def named_policy_evidence(db, query):
    if "提干" in query and re.search(r"优先|党员", query):
        return [(chunk, doc) for chunk, doc in published_chunks(db, Chunk.text.contains("优先推荐"))
                if "提干" in doc.title + chunk.text or re.search(r"入伍|征兵", doc.title)]
    if "退役士兵" in query and "助学金" in query:
        return [(chunk, doc) for chunk, doc in published_chunks(db, Chunk.text.contains("退役士兵"))
                if re.search(r"手册|助学金", doc.title)
                and re.search(r"退役士兵.{0,40}(?:资助标准|每生每年|每人每年)", re.sub(r"\s+", "", chunk.text))]
    if re.search(r"社团指导(?:老师|教师)", query) and re.search(r"补助|奖励|津贴|绩效|发钱", query):
        return [(chunk, doc) for chunk, doc in published_chunks(db, Chunk.text.contains("社团指导教师"))
                if re.search(r"社团指导教师.{0,24}绩效", re.sub(r"\s+", "", chunk.text))]
    if "国家奖学金" in query and re.search(r"打分表|评审.{0,3}打分", query):
        scoring_rows = [(chunk, doc) for chunk, doc in published_chunks(
            db, Document.title.contains("国家奖学金"), Document.title.contains("打分表"),
        ) if re.search(r"\d+\s*分", chunk.text)]
        headings = [(chunk, doc) for chunk, doc in scoring_rows
                    if re.search(r"[（(]\s*\d+\s*分[）)]", chunk.text[:120])]
        if re.search(r"各项|每项|构成|总分|占多少", query) and headings:
            return headings
        return scoring_rows[:8]
    if "奖学金" in query and "公示" in query:
        return [(chunk, doc) for chunk, doc in published_chunks(db, Chunk.text.contains("公示"))
                if ("奖学金" in chunk.text or "奖学金" in doc.title)
                and re.search(r"(?:班级|学院|全校|校内).{0,24}公示.{0,20}(?:\d+|[一二三四五六七八九十]+)\s*(?:个工作日|天)",
                              re.sub(r"\s+", "", chunk.text))]
    if "国家奖学金" in query and re.search(r"小组.{0,8}组长|谁.{0,5}任组长", query):
        return published_chunks(db, Document.title.contains("国家奖学金"), Chunk.text.contains("组长"))
    return []


def search_policy_evidence(db, query, context):
    query = policy_query(query)
    evidence, special = retriever.search(db, query, context)
    if special in {"", "missing_material"}:
        overview = national_award_overview(query)
        extra = (national_award_overview_evidence(db, overview) if overview else [])
        extra = extra or position_score_evidence(db, query) or leave_rule_evidence(db, query) or named_policy_evidence(db, query)
        if extra:
            evidence = list({chunk.id: (chunk, doc) for chunk, doc in extra + evidence}.values())
            special = ""
    if not evidence and not special:
        fallback = SAFETY_ANCHORS.search(query) or re.search(r"代替自己考试|代替他人考试|丢失书刊|不予升级", query)
        if fallback:
            evidence, special = retriever.search(db, fallback[0], context)
    if not special:
        evidence = competition_level_evidence(db, query, context, evidence)
        if "请假" in query and EXAM_ABSENCE.search(query):
            exam_hits, _ = retriever.search(db, "缺考 缓考 补考", {**context, "_candidate_limit": 4})
            leave_hits = []
            if not any("请假" in chunk.text for chunk, _ in evidence):
                leave_hits, _ = retriever.search(db, "学生请假 因病 因事", {**context, "_candidate_limit": 3})
            evidence = list({chunk.id: (chunk, doc) for chunk, doc in evidence + exam_hits + leave_hits}.values())
    if ATTENDANCE_ACTION.search(query) and special not in {"roster_match", "needs_clarification"}:
        # Activity instructions may name the person in charge without repeating the requested action.
        activity_hits = []
        for activity in dict.fromkeys(ACTIVITY_ANCHORS.findall(query)):
            if any(activity in chunk.text for chunk, _ in evidence):
                continue
            candidates, _ = retriever.search(db, activity, {**context, "_candidate_limit": 3})
            activity_hits.extend((chunk, doc) for chunk, doc in candidates if activity in chunk.text)
        if activity_hits:
            by_id = {chunk.id: (chunk, doc) for chunk, doc in activity_hits + evidence}
            evidence = list(by_id.values())

    if roster_lookup_question(query, context.get("_lookup")) and special not in {"roster_match", "roster_no_blank_title"}:
        roster = db.scalar(select(Chunk.id).join(Document).where(
            Document.status == "published", Document.parse_status == "ready",
            Chunk.location.startswith("工作表"), Chunk.text.contains("班级"),
            Chunk.text.contains("班主任")))
        if roster or not evidence:
            return [], "needs_clarification"

    extra = scope_context(db, evidence)
    if special == "roster_match" and re.search(r"考研|就业|学业|专业成长|角色", query):
        extra += db.execute(select(Chunk, Document).join(Document).where(
            Document.status == "published", Document.parse_status == "ready",
            Document.title.contains("班主任管理办法"), Chunk.text.contains("专业成长"),
            Chunk.text.contains("职业规划"))).all()[:1]
    seen = {chunk.id for chunk, _ in evidence}
    return [*evidence, *[(chunk, doc) for chunk, doc in extra if chunk.id not in seen]], special

