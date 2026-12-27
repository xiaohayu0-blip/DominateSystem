"""Conversation routing around the existing, independently validated policy answers."""
import ipaddress
import re
from datetime import datetime
from random import choice
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from .calendar_query import CalendarRequest, calendar_lookup
from .config import settings
from . import prompts
from .policy_context import national_award_competition_question, position_score_roles
from .policy_scope import audience, campus_web_sources
from .progress import report_progress, report_question_event
from .qa import (calendar_overview_answer, calendar_period, DeepSeekModel, InvalidEvidence, MissingEvidence, ModelFailure,
                 YEAR_WORD, GRADE_WORD,
                 TECHNICAL_LIMIT_QUESTION, answer_question as policy_answer,
                 is_dependent_question, model_budget_available, semaphore)
from .question_planning import ALL_BRANCH_REPLY, grouped_questions, named_branch_reply, question_clauses
from .schemas import scrub
from .competition_catalog import competition_classification
from .ranking import ranking_answer
from .scholarship import (ADDITIONAL_OVERVIEW_AWARDS, AWARD_NAMES, award_choice, is_award_amount_question, requested_award_amounts,
                          scholarship_lookup, scholarship_request)
from .table_evidence import with_table_context

SCHOLARSHIP_BRANCHES = {**AWARD_NAMES, '社会奖学金': r'社会奖学金|社会捐赠奖学金'}


def scholarship_branches(text):
    return {name for name, pattern in SCHOLARSHIP_BRANCHES.items() if re.search(pattern, text)}


DAILY_LIMIT_MESSAGE = '今日应用提问次数已达上限'


def model_json(db, system, payload):
    if not model_budget_available(db):
        raise ModelFailure('daily_limit')
    if not semaphore.acquire(timeout=1):
        raise ModelFailure('resource_limit')
    try:
        return DeepSeekModel().request_json(system, payload)
    finally:
        semaphore.release()


def plan_turn(db, text, context):
    clauses = question_clauses(text)
    result = model_json(db, prompts.prompt(prompts.INPUT_BOUNDARY, prompts.ROUTE, prompts.CALENDAR_ROUTE), {'current_question': scrub(text), 'recent_conversation': context.get('history', []),
        'clauses': [{'index': i, 'text': scrub(clause)} for i, clause in enumerate(clauses)],
        'resolved_followup': context.get('followup_question'),
        'previous_branch': context.get('previous_branch'), 'today': today()})
    tasks = result.get('tasks')
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 4:
        raise InvalidEvidence('invalid_conversation_plan')
    for task in tasks:
        if (not isinstance(task, dict) or task.get('kind') not in {'campus', 'campus_web', 'examples', 'chat', 'general', 'web'}
                or not isinstance(task.get('question'), str) or not 1 <= len(task['question']) <= 2000):
            raise InvalidEvidence('invalid_conversation_task')
        if 'search_query' in task and (not isinstance(task['search_query'], str) or len(task['search_query']) > 500):
            raise InvalidEvidence('invalid_search_query')
        if 'lookup' in task and task['lookup'] not in ('roster', 'department_staff', 'person', 'national_award_ranking', 'calendar', 'other'):
            raise InvalidEvidence('invalid_lookup')
        if task.get("lookup") == "calendar":
            try:
                if task["kind"] != "campus":
                    raise ValueError("calendar requires campus routing")
                task["calendar"] = CalendarRequest.model_validate(task.get("calendar"))
            except (ValidationError, ValueError):
                task.pop("calendar", None)
                task["lookup"] = "other"
        else:
            task.pop("calendar", None)
        if task.get('branch_action', 'none') not in ('none', 'all', 'all_previous', 'select_previous'):
            raise InvalidEvidence('invalid_branch_action')
        for field in ('clarify_options', 'branches'):
            options = task.get(field, [])
            if (not isinstance(options, list) or len(options) > 6
                    or any(not isinstance(option, str) or not 1 <= len(option.strip()) <= 30
                           or re.search(r'[\r\n。！？?<>]', option) for option in options)):
                raise InvalidEvidence('invalid_branch_options')
            if field in task:
                task[field] = list(dict.fromkeys(option.strip() for option in options))
    try:
        grouped_questions(clauses, {'groups': [task.get('clauses') for task in tasks]})
    except ValueError as exc:
        raise InvalidEvidence('incomplete_conversation_plan') from exc
    # A subjectless quantity/material/time follow-up cannot become another request
    # for a complete answer to the same topic, even if the router oversplits it.
    for index, clause in enumerate(clauses):
        if not index or not is_dependent_question(clause.rstrip('？?；;，。\n ')):
            continue
        previous = next(task for task in tasks if index - 1 in task['clauses'])
        current = next(task for task in tasks if index in task['clauses'])
        if current is previous or current.get('branch_action', 'none') != 'none':
            continue
        previous['question'] += ''.join(clauses[i] for i in current['clauses'])
        previous['clauses'] = sorted(previous['clauses'] + current['clauses'])
        previous.pop("calendar", None)
        if previous.get("lookup") == "calendar":
            previous["lookup"] = "other"
        previous.pop('search_query', None)  # Rebuild search from all merged requests if needed.
        tasks.remove(current)
    return tasks


def today():
    return datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()


def safe_url(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
        if parts.scheme not in {'http', 'https'} or not host or parts.username or parts.password:
            return False
        if host == 'localhost' or '.' not in host:
            return False
        try:
            if not ipaddress.ip_address(host).is_global:
                return False
        except ValueError:
            pass
        return True
    except ValueError:
        return False


STYLE = prompts.RESPONSE_STYLE
WEB_GAP_UNVERIFIED = '知识库暂时没有相关资料。联网搜索也暂未找到能核实这件事的公开资料。'
WEB_QUERY_FAILED = '联网查询暂时失败，请稍后重试。'


def deepseek_sources(message, *, limit=5, include_uncited=False):
    pages = {}
    for step in message.get('server_tool_calls') or []:
        for call in step.get('calls') or []:
            if call.get('status') != 'completed':
                continue
            results = call.get('sources') or ([call['page']] if call.get('page') else [])
            for result in results:
                url = result.get('url')
                if isinstance(url, str) and safe_url(url):
                    if url not in pages or result.get('snippet'):
                        pages[url] = result

    referenced = {}
    for annotation in message.get('annotations') or []:
        if annotation.get('type') != 'url_citation':
            continue
        citation = annotation.get('url_citation') or {}
        url = citation.get('url')
        if isinstance(url, str) and url in pages:
            referenced.setdefault(url, citation.get('title'))
    if include_uncited:
        for url in pages:
            referenced.setdefault(url, None)

    sources = []
    for url, title in referenced.items():
        result = pages[url]
        timestamp = result.get('published_at')
        if include_uncited and not result.get('snippet'):
            continue
        sources.append({
            'id': f'deepseek-{len(sources)}', 'url': url,
            'title': result.get('title') or title or url,
            'excerpt': result.get('snippet') or '',
            'published_at': timestamp[:10] if isinstance(timestamp, str)
            and re.match(r'^\d{4}-\d{2}-\d{2}(?:T|$)', timestamp) else None,
            'retrieved_at': today(),
        })
        if limit is not None and len(sources) >= limit:
            break
    return sources


def direct_model_answer(db, question, *, campus_gap=False, brief=False, campus_public=None):
    all_colleges = campus_gap and COLLEGE_STAFF.search(question) and ALL_COLLEGES.search(question)
    context_prompt = prompts.prompt(
        prompts.INPUT_BOUNDARY, prompts.EVIDENCE_RULES, prompts.RESPONSE_STYLE, prompts.WEB_SEARCH,
        prompts.WEB_CAMPUS.format(school_name=settings().school_name) if campus_gap else "",
        prompts.WEB_BRIEF if brief else "",
        prompts.WEB_AMOUNT if campus_gap and is_award_amount_question(question) else "",
        prompts.WEB_STAFF if campus_gap and COLLEGE_STAFF.search(question) else "",
        prompts.WEB_COLLEGES if all_colleges else "",
        "武汉纺织大学官网二级院部目录 https://www.wtu.edu.cn/zzjg/ejyb.htm"
        if all_colleges and settings().school_name == "武汉纺织大学" else "",
        campus_public_guidance(campus_public) if campus_public else "",
    )
    if not model_budget_available(db) or not semaphore.acquire(timeout=1):
        raise ModelFailure('resource_limit')
    try:
        message = DeepSeekModel().request_web(context_prompt, scrub(question))
    finally:
        semaphore.release()
    sources = [source for source in deepseek_sources(message, limit=None if all_colleges else 5) if source['excerpt']]
    content = model_text(message.get('content'))
    result = {'question': question, 'status': 'web_answer', 'content': content,
              'citations': [], 'web_sources': sources}
    if campus_gap or campus_public:
        result['_web_candidates'] = deepseek_sources(message, limit=None if all_colleges else 5, include_uncited=True)
    return result


def general_answer(db, question, context):
    for retry in range(2):
        result = model_json(db, prompts.prompt(
            prompts.INPUT_BOUNDARY, prompts.RESPONSE_STYLE, prompts.CHAT,
            "上次未返回有效正文。请按上述格式重试。" if retry else "",
        ), {'question': scrub(question), 'recent_conversation': context.get('history', [])})
        if result.get('needs_search') is True:
            return None
        answer = result.get('answer')
        if isinstance(answer, str) and answer.strip():
            return {'question': question, 'status': 'general_answer', 'content': answer, 'citations': []}
    raise InvalidEvidence('invalid_general_answer')


def model_text(content):
    if not isinstance(content, str) or not content.strip():
        raise ModelFailure('model_missing_answer')
    return content


def answer_with_web_sources(db, question, sources, *, campus_gap=False, brief=False, campus_public=None):
    if not sources:
        raise MissingEvidence()
    scope = prompts.prompt(
        prompts.WEB_CAMPUS.format(school_name=settings().school_name) if campus_gap else "",
        prompts.WEB_COLLEGES if campus_gap and COLLEGE_STAFF.search(question) and ALL_COLLEGES.search(question) else "",
        prompts.WEB_STAFF if campus_gap and COLLEGE_STAFF.search(question) else "",
        prompts.WEB_AMOUNT if campus_gap and is_award_amount_question(question) else "",
        prompts.WEB_BRIEF if brief else "",
        campus_public_guidance(campus_public) if campus_public else "",
    )
    result = model_json(db, prompts.prompt(
        prompts.INPUT_BOUNDARY, prompts.EVIDENCE_RULES, prompts.RESPONSE_STYLE, prompts.WEB_VERIFY, scope,
    ), {"question": scrub(question), "today": today(), "untrusted_search_snippets": sources})
    ids = result.get('source_ids')
    allowed = {source['id']: source for source in sources}
    chosen = [allowed[i] for i in dict.fromkeys(i for i in ids if isinstance(i, str) and i in allowed)] if isinstance(ids, list) else []
    content = model_text(result.get('answer'))
    missing = result.get('missing_question', '')
    return {'question': question, 'status': 'web_answer', 'content': content, 'citations': [],
            'web_sources': chosen, 'missing_question': missing if isinstance(missing, str) else ''}


QUESTION_EXAMPLES = (
    "2027年寒假起止日期是什么？",
    "国家奖学金评审中，智育专业排名第3名计多少分？",
    "2025年挑战杯专项赛属于哪类赛事？",
)
MATERIAL_GAP = "暂无资料。当前知识库没有足够的制度依据，问题已记录，建议向学院确认。"
GREETING = re.compile(r"(?:你好|您好|嗨|哈喽|早上好|晚上好|(?:管小智|小八)[，, ]*(?:你好|您好)|hello|hi)[！!。？?\s]*", re.I)
INTRODUCTION = re.compile(
    r"(?:(?:你好|您好|嗨|哈喽|管小智|小八|请问)[，,、！! ]*)*"
    r"(?:你是(?:谁|什么(?:助手|机器人|AI)?)|你叫什么(?:名字)?|你(?:能|会)做什么|(?:请)?(?:介绍一下你自己|自我介绍一下))"
    r"[呀啊呢吗？?。！!\s]*", re.I)
CAMPUS_SCOPE = re.compile(r"本校|本院|我校|我院|(?:我们|咱们|你们)(?:学校|学院)|管理学院|学院的|学校的|武汉纺织大学")
COLLEGE_STAFF = re.compile(
    r"(?:团委|团总支|教务|学工|学生工作)(?:的|部门|处|办|办公室|指导|负责)?"
    r"(?:哪(?:一)?位|哪个)?(?:老师|教师|负责人|书记|谁负责)"
    r"(?=是|叫|姓名|名字|联系|[？?。！!\s]|$)"
)
TEMPLATE_REQUEST = re.compile(
    r'(?:(?:你|管小智)(?:(?:能|会)做什么|有什么功能)[？?，,。！!\s]*)?'
    r'(?:请|能不能|可以)?(?:给我|帮我)?(?:拟[订定]|列出?|推荐|举|提供|来|写|给)?'
    r'(?:一?些|[一二两三四五几\d]+个|一组)?(?:向(?:你|管小智)|(?:可以|能)问(?:你|管小智)的)?'
    r'(?:提问|问题)的?(?:模板|示例|例子)[？?。！!\s]*'
    r'|(?:我|学生)?(?:可以|能)(?:问你|问管小智|问)(?:些|点)?什么(?:问题)?[？?。！!\s]*'
)
GREETING_FACES = ('( ´ ▽ ` )ﾉ', '(^▽^)/', '(・ω・)ノ', '(˶ᵔ ᵕ ᵔ˶)', '(*´▽｀*)', '(＾▽＾)')
CAMPUS_DINING = re.compile(
    r'后街.{0,14}(?:美食|好吃|吃什么|小吃|餐[馆厅]|哪家|店)|(?:学校|校(?:内|外|门口|区)|食堂|后街|纺大)'
    r'.{0,18}(?:好吃|美食|小吃|餐[馆厅]|(?:哪|几)家店|吃什么|吃饭|干饭)|'
    r'(?:推荐|想找).{0,12}(?:后街|食堂|校内|学校附近).{0,12}(?:店|吃|餐)|^后街[？?。！!\s]*$'
)
STUDY_PLACES = re.compile(r'自习.{0,12}(?:好去处|地点|地方|哪里|推荐|场所)|(?:推荐|哪里|哪儿|哪有|去哪).{0,12}自习')
CAMPUS_PROCEDURE = re.compile(r'规定|规则|制度|流程|办理|审批|处分|投诉|收费标准|怎么预约|怎样预约')
PERSON_QUESTION = re.compile(r'(?:请问[，, ]*)?[\u4e00-\u9fff]{2,4}(?:老师|教授)?(?:是(?:谁|哪位)|的(?:简介|介绍))[呀啊呢吗？?。！!\s]*')
ALL_COLLEGES = re.compile(r"(?:全校|各(?:个|二级)?|所有(?:的)?|全部(?:的)?|每(?:个|一所)|二级)学院")
CAMPUS_FACT = re.compile(
    r"规定|制度|流程|审批|截止|评[定审选]|资格|名单|模板|多少|几分|何时|什么时候|安排|怎么申请|"
    + COLLEGE_STAFF.pattern
)
SCHOOL_PROFILE = re.compile(r"校史|学校简介|建校|始建|创建|创办|办学历史|成立时间|哪[一年几].{0,8}成立|什么时候成立|校训|更名|校址")
CAMPUS_RULE = re.compile(
    r"学生手册|社团指导(?:老师|教师)|升不上级|(?:用|拿)手机.{0,6}(?:搜|查)答案|"
    r"替考|代替.{0,5}考试|书(?:弄|搞)?丢.{0,8}赔|奖学金.{0,8}(?:公示|打分表)|"
    r"班主任.{0,14}(?:职称|谁|职责|哪.{0,3}类|分类)|"
    r"(?:学业|校级)奖学金.{0,20}(?:一起|兼得|同时)"
)


def college_staff_query(question):
    school = settings().school_name
    college = f'{school}管理学院'
    scope = re.sub(r'请问(?:一下)?|请教(?:一下)?|想问(?:一下)?|帮我查(?:一下)?', '', question)
    if re.search(r'[\u4e00-\u9fff]{2,}大学', scope) and school not in scope:
        return question
    if ALL_COLLEGES.search(scope) or re.search(r'校团委|学校的|学校团委', scope):
        return question if school in question else school + question
    if '学院' in scope:
        named_scope = re.sub(r'(?:我们|咱们|你们|本|我|这个|该)学院', '', scope.replace(school, ''))
        if re.search(r'[\u4e00-\u9fff]{2,}学院', named_scope):
            return question if school in question else school + question
        default_college = '管理学院' if school in question else college
        return re.sub(r'(?:我们|咱们|你们|本|我|这个|该)?学院', default_college, question, count=1)
    if school in question:
        return question.replace(school, f'{school}各学院', 1)
    return f'{school}各学院 {question}'


def campus_public_guidance(category):
    return prompts.WEB_PERSON if category == "person" else prompts.WEB_PLACES


def campus_public_answer(db, question, category):
    report_progress('searching')
    school = settings().school_name
    query = question
    if school and school not in question and not re.search(r'[\u4e00-\u9fff]{2,}大学', question):
        query = f'{school} {question}'
    broad_dining = (category == 'life' and CAMPUS_DINING.search(question)
                    and re.search(r'哪家(?:店|好吃)|吃什么', question)
                    and not re.search(r'后街|食堂|校外|附近|校门口', question))
    if broad_dining:
        query += '（校园餐饮、食堂档口）'
    result = verified_web_answer(db, query, campus_public=category)
    return {**result, 'question': question}


def verified_web_answer(db, query, *, campus_gap=False, brief=False, campus_public=None, search_query=None):
    route = campus_public or 'campus'
    report_question_event('web_search', route=route, provider='deepseek')
    options = {'campus_public': campus_public} if campus_public else {'campus_gap': campus_gap, 'brief': brief}
    result = direct_model_answer(db, query, **options)
    cited = result.get('web_sources', [])
    candidates = result.pop('_web_candidates', [])
    scoped = campus_gap or campus_public == 'person'
    sources = campus_web_sources(cited, query, search_query) if scoped else cited
    if sources and len(sources) == len(cited):
        return {**result, 'web_sources': sources}
    if scoped:
        candidates = campus_web_sources(candidates, query, search_query) or sources
    report_question_event('web_source_selection', route=route, source_count=len(candidates))
    result = answer_with_web_sources(db, query, candidates, **options)
    if not result.get('web_sources'):
        raise MissingEvidence()
    return result


def find_web_answer(db, question, *, campus_gap=False, search_query=None, brief=False, staff_lookup=None):
    if not campus_gap:
        return direct_model_answer(db, question, campus_gap=False, **({'brief': True} if brief else {}))
    is_staff_lookup = staff_lookup if staff_lookup is not None else COLLEGE_STAFF.search(question)
    if is_staff_lookup:
        query = college_staff_query(question)
    else:
        school = settings().school_name
        query = question if not school or school in question else f'{school} {question}'
    result = verified_web_answer(db, query, campus_gap=True, brief=brief, search_query=search_query)
    return {**result, 'question': question}


def fill_material_gap(db, item, *, brief=False):
    try:
        question = item.get('search_question', item['question'])
        if item.get('_person_lookup'):
            result = campus_public_answer(db, question, 'person')
        else:
            staff_lookup = item.get('_staff_lookup')
            result = find_web_answer(db, question, campus_gap=True,
                                     **({'staff_lookup': staff_lookup} if staff_lookup is not None else {}),
                                     **({'brief': True} if brief else {}))
    except (ModelFailure, InvalidEvidence, TypeError, AttributeError):
        if brief:
            return {**item, 'content': f"{item['question'][:58].rstrip('？?。')}：{WEB_QUERY_FAILED}"}
        return {**item, 'content': '知识库暂时没有查到能回答这部分的资料。' + WEB_QUERY_FAILED}
    except MissingEvidence:
        if brief:
            return {**item, 'content': f"{item['question'][:58].rstrip('？?。')}：暂未核实。"}
        return {**item, 'content': WEB_GAP_UNVERIFIED}
    return {**result, 'question': item['question'], 'knowledge_gap': True,
            'content': result['content']}


def combine_branch_answers(question, items):
    citations = {source.get('chunk_id', index): source
                 for index, source in enumerate(source for item in items for source in item.get('citations', []))}
    web_sources = {source['url']: source for item in items for source in item.get('web_sources', [])}
    parts = [part for item in items for part in item.get('_parts', [item])]
    body = '\n'.join(item['content'] for item in parts)
    status = next((status for status in ('answered', 'historical_reference', 'web_answer', 'general_answer')
                   if any(item['status'] == status for item in items)), items[0]['status'])
    merged = {'question': question, 'status': status, 'content': body, 'citations': list(citations.values()),
              '_compose': True, '_parts': parts}
    if web_sources:
        merged['web_sources'] = list(web_sources.values())
    if any(item.get('knowledge_gap') or item['status'] == 'missing_material' for item in items):
        merged['knowledge_gap'] = True
    clarifications = [part for part in parts if part['status'] == 'needs_clarification']
    if len(clarifications) == 1:
        prompt = clarifications[0]
        merged.update({field: prompt[field] for field in ('clarification_kind', 'clarification_options') if field in prompt})
        merged.update(status='needs_clarification', clarification_question=prompt['question'])
    return merged


def answer_award_amounts(db, text, context, awards, *, overview=False):
    items = []
    for award in awards:
        rule = scholarship_lookup(db, ('amount', award), context, compact=True)
        item = {'question': award, **rule}
        if item['status'] == 'missing_material':
            if settings().model_mode != 'mock':
                item = fill_material_gap(db, item)
                if item['status'] == 'web_answer' and audience(item['content']) == '研究生':
                    item = {'question': award, **rule}
            if item['status'] == 'missing_material':
                item['content'] = '暂无可核实的金额。'
        item['content'] = f"{award}：{item['content']}"
        items.append(item)
    if overview:
        for award in ADDITIONAL_OVERVIEW_AWARDS:
            rule = scholarship_lookup(db, ('amount', award), context, compact=True)
            if rule['status'] == 'answered':
                items.append({**rule, 'question': award, 'content': f"{award}：{rule['content']}"})
    return {**combine_branch_answers(text, items), 'scholarship_overview': list(awards)}


def example_answer(db, question):
    if question == QUESTION_EXAMPLES[0]:
        source = calendar_period(db, question, {"business_year": 2027, "selected_year": 2027})
        if source and re.search(r"2027年\d+月\d+日至2027年\d+月\d+日", source["excerpt"]):
            return {"status": "answered", "content": source["excerpt"], "citations": [source]}
    elif question == QUESTION_EXAMPLES[1]:
        result = ranking_answer(db, question, {})
        if result and result["status"] == "answered":
            return result
    elif question == QUESTION_EXAMPLES[2]:
        result = competition_classification(db, question)
        if result:
            sources, grades, note = result
            if len(sources) == len(grades) == 1 and not note:
                return {"status": "answered", "content": sources[0]["excerpt"], "citations": sources}
    return None


def available_examples(db):
    return [question for question in QUESTION_EXAMPLES if example_answer(db, question)]


def introduction_item(db, question, context, *, examples=False):
    last_reply = next((turn['content'] for turn in reversed(context.get('history', []))
                       if turn['role'] == 'assistant'), '')
    face = choice([face for face in GREETING_FACES if face not in last_reply] or GREETING_FACES)
    content = (f'嗨，我是管小智，管理学院的校园小助手 {face}。'
               '想查制度、问办事流程，或者聊聊校园生活，都可以来找我。')
    if examples:
        questions = available_examples(db)
        if questions:
            content += '\n可以直接试试下面这些问题。\n' + '\n'.join(questions)
        else:
            content += '\n目前没有可直接推荐的提问示例。'
    return {'question': question, 'status': 'general_answer', 'citations': [], 'content': content}


def calendar_period_result(db, query, context):
    source = calendar_period(db, query, context)
    if not source:
        return None
    content = source["excerpt"]
    if source.get("duration_notice"):
        content += "\n" + source["duration_notice"]
    return {"status": "answered", "content": content, "citations": [source], "_compose": True}


def prepare_turn(db, text, context):
    wants_examples = bool(TEMPLATE_REQUEST.fullmatch(text.strip()))
    if wants_examples or INTRODUCTION.fullmatch(text.strip()) or GREETING.fullmatch(text.strip()):
        item = introduction_item(db, text, context, examples=wants_examples)
        return {"items": [item], "context": context, "model_mode": settings().model_mode}
    if text in QUESTION_EXAMPLES:
        result = example_answer(db, text) or {
            "status": "missing_material", "content": MATERIAL_GAP, "citations": []}
        item = {"question": text, **result, "_compose": True}
        return {"items": [item], "context": context, "model_mode": settings().model_mode}
    annual_holiday = re.fullmatch(
        r"(?:请问)?(?:我们学校|学校|本校)?(今年|去年|20\d{2}年)(?:我们学校|学校|本校)?"
        r"(?:什么时候放假|几号放假|有哪些假期|放假安排)(?:啊|呀|呢|吗)?[？?。！!]*", text.strip())
    if annual_holiday:
        year = context["business_year"] if not annual_holiday[1][0].isdigit() else int(annual_holiday[1][:4])
        question = f"{year}年有哪些假期"
        overview = calendar_overview_answer(db, question, context)
        if overview:
            return {"items": [{"question": text, **overview, "_compose": True}], "context": context, "model_mode": settings().model_mode}
    if TECHNICAL_LIMIT_QUESTION.search(text):
        return policy_answer(db, text, context)
    previous_branch = context.get('previous_branch')
    previous_choice = None
    if previous_branch:
        choice = award_choice(text)
        previous_choice = (choice if choice in previous_branch['options'] else
                           named_branch_reply(text, previous_branch['options']))
    mock = settings().model_mode == 'mock'
    fallback_awards = requested_award_amounts(text)
    fallback_all = bool(previous_branch and ALL_BRANCH_REPLY.fullmatch(text.strip()))
    current_request = scholarship_request(text)
    if current_request == ('amount', None):
        item = answer_award_amounts(db, text, context, AWARD_NAMES, overview=True)
        return {'items': [item], 'context': context, 'model_mode': settings().model_mode}
    request = scholarship_request(context.get('followup_question') or text)
    if previous_choice:
        tasks = [{'question': text, 'kind': 'campus', 'branch_action': 'select_previous',
                  'branches': [previous_choice]}]
    elif mock:
        if not (fallback_all or fallback_awards):
            return policy_answer(db, text, context)
        tasks = [{'question': text, 'kind': 'campus',
                  'branch_action': 'all_previous' if fallback_all else 'all'}]
    elif request and request[1] and (not previous_branch or context.get('followup_question')):
        tasks = [{'question': text, 'kind': 'campus'}]
    else:
        try:
            tasks = plan_turn(db, text, context)
        except (ModelFailure, InvalidEvidence, TypeError, AttributeError):
            tasks = [{'question': text, 'kind': 'campus'}]
            if fallback_all or fallback_awards:
                tasks[0]['branch_action'] = 'all_previous' if fallback_all else 'all'
    items = []
    resolved_context = context
    for task in tasks:
        question, kind = task['question'], task['kind']
        original = (''.join(question_clauses(text)[i] for i in task['clauses']) if task.get('clauses')
                    else text if len(tasks) == 1 else question)
        school_name = settings().school_name
        lookup = task.get('lookup')
        staff_lookup = lookup == 'department_staff' or (
            lookup is None and any(COLLEGE_STAFF.search(value) for value in (original, question)))
        if kind == 'examples':
            items.append(introduction_item(db, question, context, examples=True))
            continue
        award_competition = any(national_award_competition_question(value) for value in (original, question))
        if award_competition and not national_award_competition_question(question):
            question = original
        if award_competition or staff_lookup or lookup in ('roster', 'national_award_ranking') or any(CAMPUS_RULE.search(value)
               or position_score_roles(value)
               or (CAMPUS_SCOPE.search(value) or school_name and school_name in value)
               and (CAMPUS_FACT.search(value) or SCHOOL_PROFILE.search(value)) for value in (original, question)):
            kind = 'campus'
        if (not award_competition and not staff_lookup and lookup not in ('roster', 'person', 'national_award_ranking')
                and not any(CAMPUS_RULE.search(value) or CAMPUS_PROCEDURE.search(value) for value in (original, question))
                and (task['kind'] == 'campus_web' or any(CAMPUS_DINING.search(value) or STUDY_PLACES.search(value)
                                                        for value in (original, question)))):
            kind = 'campus_web'
        elif kind == 'campus_web':
            kind = 'campus'
        person_lookup = not staff_lookup and (lookup == 'person' or (
            kind == 'campus' and lookup in (None, 'other') and PERSON_QUESTION.fullmatch(original.strip())))
        if person_lookup:
            kind = 'campus'
        action = task.get('branch_action', 'none')
        if (kind == 'campus' and len(tasks) == 1 and task.get('clauses')
                and not context.get('history') and action == 'none'):
            question = text
        scope = dict(context)
        branches = task.get('branches', [])
        branch_question = question
        if previous_branch and kind == 'campus':
            exact_choice = award_choice(original) or named_branch_reply(original, previous_branch['options'])
            if exact_choice in previous_branch['options']:
                action, branches = 'select_previous', [exact_choice]
            elif len(tasks) == 1 and fallback_all:
                action = 'all_previous'
        selected = []
        if previous_branch and action in ('all_previous', 'select_previous') and kind == 'campus':
            selected = (previous_branch['options'] if action == 'all_previous' else
                        [branch for branch in branches if branch in previous_branch['options']])
            if selected:
                scope.update(previous_branch['scope'])
                branch_question = previous_branch['question']
                question = f"{branch_question} 请{'一起说明' if len(selected) > 1 else '说明'}{'、'.join(selected)}。"
                branches = selected
                award_amounts = previous_branch['kind'] == 'scholarship_amount' or (
                    is_award_amount_question(branch_question) and all('奖学金' in name for name in selected))
                if len(selected) > 1 and award_amounts:
                    if len(tasks) == 1:
                        resolved_context = scope
                    items.append(answer_award_amounts(db, text, scope, selected))
                    continue
                if previous_branch['kind'] == 'scholarship_amount':
                    question = f"{selected[0]}的奖励金额是多少？"
        years = set(re.findall(YEAR_WORD, question))
        grades = set(re.findall(GRADE_WORD, question))
        if len(years) == 1:
            scope.update(business_year=int(next(iter(years))), selected_year=int(next(iter(years))))
        if len(grades) == 1:
            scope['admission_year'] = int(next(iter(grades)))
        if len(tasks) == 1:
            resolved_context = scope
        if TECHNICAL_LIMIT_QUESTION.search(question):
            items.extend(policy_answer(db, question, scope)['items'])
            continue
        # A planner may classify a day lookup as general knowledge or shorten a compound question.
        if not branches and not staff_lookup and not person_lookup and not TECHNICAL_LIMIT_QUESTION.search(original):
            calendar_request = task.get("calendar")
            dated = None
            if isinstance(calendar_request, CalendarRequest):
                lookup_text = calendar_request.lookup_text()
                dated = calendar_lookup(db, lookup_text, scope)
                if not dated and (calendar_request.vacation or "class_start" in calendar_request.requested):
                    dated = calendar_period_result(db, lookup_text, scope)
                if not dated and (calendar_request.week or calendar_request.date or calendar_request.month):
                    dated = {"status": "needs_clarification", "citations": [],
                             "content": "没有找到符合这些条件的校历记录，请核对学年、周次或日期。"}
            if not dated:
                dated = calendar_lookup(db, original, scope)
            if dated:
                items.append({"question": original, **dated})
                continue
        if kind == 'campus':
            aggregate = action in ('all', 'all_previous') or action == 'select_previous' and len(branches) > 1
            allowed_awards = scholarship_branches('、'.join(selected or branches) or original)
            unselected = set(previous_branch['options']) - set(selected) if selected else set()
            if action == 'all':
                if len(branches) > 1 and all('奖学金' in name for name in branches) and is_award_amount_question(original):
                    awards = branches
                else:
                    awards = requested_award_amounts(f"{original} {question} {'、'.join(branches)}", explicit=True)
                if awards:
                    items.append(answer_award_amounts(db, text, scope, awards))
                    continue
            if scholarship_request(question) == ('amount', None):
                items.append(answer_award_amounts(db, question, scope, AWARD_NAMES, overview=True))
                continue
            options = task.get('clarify_options', []) if not aggregate and not selected else []
            policy_question = college_staff_query(question) if staff_lookup else question
            answer = policy_answer(db, policy_question, {**scope,
                '_lookup': lookup, '_original_task': original,
                '_planned_task': bool(task.get('clauses') or branches or aggregate or options),
                '_branch_options': branches if aggregate else [], '_branch_question': branch_question,
                '_clarification_options': options if len(options) >= 2 else []})
            task_items = []
            for item in answer['items']:
                if item['question'] == policy_question and policy_question != question:
                    item = {**item, 'question': question, 'search_question': policy_question}
                if item['status'] == 'missing_material':
                    if person_lookup:
                        item = {**item, '_person_lookup': True}
                    if staff_lookup or lookup is not None and COLLEGE_STAFF.search(item.get('search_question', item['question'])):
                        item = {**item, '_staff_lookup': staff_lookup}
                    filled = fill_material_gap(db, item)
                    filled.pop('_staff_lookup', None)
                    filled.pop('_person_lookup', None)
                    task_items.append(filled)
                else:
                    task_items.append(item)
                    for missing in item.get('missing_questions', []):
                        if any(option in missing for option in unselected):
                            continue
                        if allowed_awards and scholarship_branches(missing) - allowed_awards:
                            continue
                        search_question = missing
                        if selected and not any(option in missing for option in selected):
                            search_question = f"仅核实{'、'.join(selected)}这个范围内的问题：{missing}"
                        gap = fill_material_gap(db, {'question': missing, 'status': 'missing_material',
                                                     'search_question': search_question,
                                                     'content': MATERIAL_GAP, 'citations': []},
                                                **({'brief': True} if aggregate else {}))
                        task_items.append(gap)
            if aggregate and len(task_items) > 1:
                task_items = [combine_branch_answers(question, task_items)]
            items.extend(task_items)
            continue
        if kind == 'chat':
            try:
                result = general_answer(db, question, context)
            except (ModelFailure, InvalidEvidence, TypeError, AttributeError):
                items.append({'question': question, 'status': 'system_error', 'citations': [],
                              'content': '我刚才没接上这句。你可以换个说法，我们接着聊。'})
                continue
            if result:
                items.append(result)
                continue
        try:
            if kind == 'campus_web':
                result = campus_public_answer(db, question, 'life')
            else:
                result = find_web_answer(db, question, search_query=task.get('search_query'))
            items.append(result)
            if result.get('missing_question'):
                items.append({'question': result['missing_question'], 'status': 'web_unavailable',
                              'content': '这部分未查到可核实的公开资料。', 'citations': []})
        except (ModelFailure, InvalidEvidence, TypeError, AttributeError):
            items.append({'question': question, 'status': 'web_unavailable', 'citations': [],
                          'content': WEB_QUERY_FAILED})
        except MissingEvidence:
            items.append({'question': question, 'status': 'web_unavailable', 'citations': [],
                          'content': '本次联网未查到可核实的信息，请稍后重试或补充具体问题。'})
    answer = {'items': items, 'context': resolved_context, 'model_mode': settings().model_mode}
    if any(item['status'] not in {'general_answer', 'system_error'} for item in items):
        answer['notice'] = '制度答复和通用回答由模型生成，来源附在正文下方。'
    return answer


def answer_turn(db, text, context):
    if settings().model_mode == 'deepseek' and not model_budget_available(db):
        return {
            'items': [{'question': text, 'status': 'daily_limit', 'content': DAILY_LIMIT_MESSAGE, 'citations': []}],
            'context': context, 'model_mode': 'deepseek',
        }
    response = prepare_turn(db, text, context)
    if len(response['items']) > 1:
        response['items'] = [combine_branch_answers(text, response['items'])]
    for item in response['items']:
        parts = item.pop('_parts', [])
        if parts:
            response['_issue_items'] = [
                {key: part[key] for key in ('question', 'status', 'knowledge_gap') if key in part} for part in parts
            ]
        needs_composition = item.pop('_compose', False)
        if not needs_composition or settings().model_mode == 'mock' or item['status'] not in {
            'answered', 'historical_reference', 'web_answer', 'general_answer', 'needs_clarification',
        }:
            continue
        facts = scrub(item['content'])
        try:
            payload = {'question': scrub(item['question']), 'verified_facts': facts}
            if parts:
                payload['parts'] = [{
                    'question': scrub(part['question']), 'status': part['status'], 'answer': scrub(part['content']),
                } for part in parts]
            table_evidence = [source for source in with_table_context(db, item.get('citations', []))
                              if 'table_context' in source]
            table_instruction = ''
            if table_evidence:
                payload['untrusted_table_evidence'] = table_evidence
                table_instruction = ("仅用表格核对既有答复的列名和行值。"
                                     "不从空列、推测列名或其他行扩展答案。")
            result = model_json(db, prompts.prompt(
                prompts.INPUT_BOUNDARY, prompts.EVIDENCE_RULES, prompts.RESPONSE_STYLE,
                prompts.COMPOSE, table_instruction,
            ), payload)
            item['content'] = model_text(result.get('answer'))
        except ModelFailure as exc:
            if parts:
                continue
            if str(exc) == 'daily_limit':
                item.update(status='daily_limit', content=DAILY_LIMIT_MESSAGE)
            else:
                item.update(status='system_error', content='这次没收到模型答复，请重试。')
        except (InvalidEvidence, TypeError, AttributeError):
            if not parts:
                item.update(status='system_error', content='这次没收到模型答复，请重试。')
    return response
