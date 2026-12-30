"""Bounded local query expansion. No model calls or changes to conversation routing."""
import logging
import re
from collections.abc import Callable

logger = logging.getLogger(__name__)

# Append search vocabulary, keeping every condition and negation in the original.
INTENTS = (
    (r"多少钱|发多少|给多少|几块钱", "金额 奖励标准"),
    (r"几分|多少分|算分|加分", "计分 标准"),
    (r"咋办|怎么办理|怎么申请|咋申请|怎么弄", "申请 办理 流程"),
    (r"能申请|能评|能报|有资格|能拿", "申请 条件 资格"),
    (r"什么时候|啥时候|哪天|几号", "时间 安排"),
    (r"找谁|找哪个|找哪里", "负责 部门"),
    (r"要交啥|交什么|带啥", "提交 材料"),
    (r"会咋样|会怎样|会怎么处理|会受什么", "处理 规定"),
)


def variants(question):
    hints = [hint for pattern, hint in INTENTS if re.search(pattern, question)]
    compact = re.sub(r"^(?:请问一下|我想问一下|请问|想问下|老师好)[，, ]*", "", question)
    compact = re.sub(r"[啊呀呢吗嘛吧哦？?！!。 ]+$", "", compact)
    queries = [f"{question} {hint}" for hint in hints]
    if len(compact) >= 4 and compact != question:
        queries.append(compact)
    return queries[:2]


def augment(question, primary, search, limit):
    queries = variants(question)
    if not queries:
        return primary
    try:
        from langchain_classic.retrievers.multi_query import MultiQueryRetriever
        from langchain_core.documents import Document
        from langchain_core.retrievers import BaseRetriever
        from langchain_core.runnables import RunnableLambda
        from langsmith import tracing_context

        rows = {c.id: (c, d) for c, d in primary}

        class LocalSearch(BaseRetriever):
            lookup: Callable

            def _get_relevant_documents(self, query, *, run_manager):
                hits, special = self.lookup(query)
                if special:
                    return []
                result = []
                for c, d in hits[:3]:
                    rows[c.id] = (c, d)
                    result.append(Document(page_content=c.id))
                return result

        with tracing_context(enabled=False):
            multi = MultiQueryRetriever(retriever=LocalSearch(lookup=search),
                                        llm_chain=RunnableLambda(lambda _: queries), verbose=False)
            hits = multi.invoke(question)
        # Preserve the strongest original evidence. Avoid counting a chunk twice.
        extra = [rows[hit.page_content] for hit in hits]
        merged = primary[:1] + extra[:1] + primary[1:] + extra[1:]
        return list({c.id: (c, d) for c, d in merged}.values())[:limit]
    except Exception as exc:
        logger.warning("Multi-query fallback (%s)", type(exc).__name__)
        return primary
