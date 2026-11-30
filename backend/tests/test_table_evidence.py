import pytest
from sqlalchemy import select

from app import conversation
from app.config import settings
from app.db import SessionLocal
from app.models import Chunk, Document
from app.qa import DeepSeekModel
from app.retrieval import build_chunks, citation
from app.table_evidence import with_table_context


@pytest.mark.parametrize('question', ['王双喜是谁', '王双喜呢'])
def test_person_lookup_sends_the_matched_rows_with_their_own_columns(monkeypatch, question):
    monkeypatch.setattr(settings(), 'model_mode', 'deepseek')
    monkeypatch.setattr(conversation, 'plan_turn', lambda *args: [{'question': question, 'kind': 'campus'}])

    def generate(self, system, payload):
        source = next(s for s in payload['untrusted_evidence'] if '王双喜' in s['excerpt'])
        table = source['table_context']
        assert (table['table'], table['row_number'], table['header_row']) == ('工作表 名单', 12, 2)
        assert table['fields'] == [
            {'column': 1, 'header': '', 'value': ''},
            {'column': 2, 'header': '辅导员', 'value': '王双喜'},
            {'column': 3, 'header': '班级', 'value': '物流12601'},
            {'column': 4, 'header': '班主任', 'value': '余牛'},
        ]
        assert '以同一行的列名和单元格对应关系为准' in system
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
