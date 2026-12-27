import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app import conversation
from app.config import settings
from app.db import SessionLocal
from app.models import Chunk, Document
from app.qa import DeepSeekModel
from app.retrieval import build_chunks, citation
from app.storage import store
from app.table_evidence import with_table_context


@pytest.mark.parametrize('question', ['王双喜是谁', '王双喜呢'])
def test_person_lookup_sends_the_matched_rows_with_their_own_columns(monkeypatch, question):
    monkeypatch.setattr(settings(), 'model_mode', 'deepseek')
    monkeypatch.setattr(conversation, 'plan_turn', lambda *args: [{'question': question, 'kind': 'campus'}])

    def generate(self, system, payload):
        source = next(s for s in payload['untrusted_evidence'] if '王双喜' in '\n'.join(s['lines'].values()))
        table = source['table_context']
        assert (table['table'], table['row_number'], table['header_row']) == ('工作表 名单', 12, 2)
        assert table['fields'] == [
            {'column': 1, 'header': '', 'value': ''},
            {'column': 2, 'header': '辅导员', 'value': '王双喜'},
            {'column': 3, 'header': '班级', 'value': '物流12601'},
            {'column': 4, 'header': '班主任', 'value': '余牛'},
        ]
        assert 'table_context 的工作表、表头、行列' in system
        assert '不挪用邻列' in system and 'merged_from_row' in system
        return {'answer': '王双喜是物流12601班的辅导员。', 'selections': [{'chunk_id': source['chunk_id']}]}

    monkeypatch.setattr(DeepSeekModel, 'request_json', generate)
    with SessionLocal() as db:
        doc = Document(title='各年级班主任信息统计表.xlsx', status='published')
        db.add(doc)
        db.flush()
        build_chunks(db, doc, [
            ('工作表 旧表 第1行', ' | 班主任 | 班级 | 辅导员'),
            ('工作表 名单 第1行', '管理学院各班名单 |  |  | '),
            ('工作表 名单 第2行', ' | 辅导员 | 班级 | 班主任'),
            ('工作表 名单 第12行', ' | 王双喜 | 物流12601 | 余牛'),
        ])
        item, = conversation.answer_turn(db, question, {'business_year': 2026, 'admission_year': None})['items']
    assert item['content'] == '王双喜是物流12601班的辅导员。'
    assert item['citations'][0]['excerpt'] == '| 王双喜 | 物流12601 | 余牛'
    assert 'table_context' not in item['citations'][0]


@pytest.mark.parametrize(('location', 'table'), [('第{}行', 'CSV'), ('表2第{}行', '表2')])
def test_generic_table_preserves_full_rows_and_blank_values(location, table):
    long_value = '按要求组织实践考核并记录评分依据。' * 52
    with SessionLocal() as db:
        doc = Document(title='考核安排', status='published')
        db.add(doc)
        db.flush()
        build_chunks(db, doc, [
            (location.format(1), '课程 | 考核方式 | 负责人'),
            (location.format(2), f'统计学 | {long_value} | '),
            (location.format(3), '计量经济学 | 考察'),
        ])
        chunks = db.scalars(select(Chunk).where(Chunk.document_id == doc.id)).all()
        hit = next(chunk for chunk in chunks if chunk.location == f'{location.format(2)} · 字符651')
        ambiguous = next(chunk for chunk in chunks if chunk.location == f'{location.format(3)} · 字符1')
        source, unaligned = with_table_context(db, [citation(hit, doc), citation(ambiguous, doc)])
    context = source['table_context']
    assert context['table'] == table and context['row_number'] == 2
    assert context['fields'] == [
        {'column': 1, 'header': '课程', 'value': '统计学'},
        {'column': 2, 'header': '考核方式', 'value': long_value},
        {'column': 3, 'header': '负责人', 'value': ''},
    ]
    assert unaligned['table_context']['row_cells'] == ['计量经济学', '考察']
    assert 'fields' not in unaligned['table_context']


@pytest.mark.parametrize(('question', 'kind'), [
    ('国家奖学金评审打分表里，A+类竞赛省级二等奖能加多少分？', 'campus'),
    ('评国奖时，A+类竞赛省级二等奖算几分？', 'campus_web'),
])
def test_national_award_competition_uses_the_verified_merged_level(monkeypatch, question, kind):
    rows = [
        ['项目', '级别', '等级/名次', '国家A+类赛事记分', '说明'],
        ['学科竞赛', '国家级', 1, 20, '获奖等级以证书为准'],
        [None, None, 2, 15, None],
        [None, '省部级', 1, 8, None],
        [None, None, 2, 6, None],
        [None, None, 3, 4, None],
    ]
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    sheet.merge_cells('A2:A7')
    sheet.merge_cells('B2:B3')
    sheet.merge_cells('B4:B5')
    path = store.path('national-award.xlsx')
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    book.close()

    monkeypatch.setattr(settings(), 'model_mode', 'deepseek')
    monkeypatch.setattr(conversation, 'plan_turn', lambda *args: [{'question': question, 'kind': kind}])
    monkeypatch.setattr(conversation, 'campus_public_answer', lambda *a: pytest.fail('应先查学院的国奖打分表'))

    def generate(self, system, payload):
        sources = [source for source in payload['untrusted_evidence'] if 'table_context' in source]
        assert all('学生手册' not in source['title'] for source in payload['untrusted_evidence'])
        by_row = {source['table_context']['row_number']: source for source in sources}
        target = by_row[5]
        fields = {field['header']: field for field in target['table_context']['fields']}
        assert fields['项目']['value'] == '学科竞赛'
        assert fields['级别'] == {'column': 2, 'header': '级别', 'value': '省部级', 'merged_from_row': 4}
        assert fields['等级/名次']['value'] == '2'
        assert fields['国家A+类赛事记分']['value'] == '6'
        assert by_row[3]['table_context']['fields'][1]['value'] == '国家级'
        assert by_row[6]['table_context']['fields'][1]['value'] == ''
        return {'answer': '国奖评审这一项的基准分是6分。', 'selections': [
            {'chunk_id': target['chunk_id']}, {'chunk_id': by_row[4]['chunk_id']},
        ]}

    monkeypatch.setattr(DeepSeekModel, 'request_json', generate)
    with SessionLocal() as db:
        doc = Document(title='管理学院国家奖学金评审打分表.xlsx', original_name=path.name,
                       storage_key=path.name, status='published')
        handbook = Document(title='学生手册.pdf', status='published', business_year=2026)
        db.add_all([doc, handbook])
        db.flush()
        build_chunks(db, doc, [(f'工作表 Sheet 第{number}行', ' | '.join('' if value is None else str(value) for value in row))
                               for number, row in enumerate(rows, 1)])
        build_chunks(db, handbook, [
            ('第164页 · 学科竞赛计分结构化 · 省市区级', 'A+类学科竞赛省市区级二等奖或同级奖：20分。'),
        ], structured=True)
        item, = conversation.answer_turn(db, question, {'business_year': 2026, 'admission_year': None})['items']
    assert item['content'] == '国奖评审这一项的基准分是6分。'
    assert {source['location'] for source in item['citations']} == {
        '工作表 Sheet 第4行 · 字符1', '工作表 Sheet 第5行 · 字符1',
    }
    assert all('table_context' not in source for source in item['citations'])
