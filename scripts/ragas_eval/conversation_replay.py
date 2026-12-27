import json
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

sys.path.insert(0, os.getenv("RAGAS_APP_ROOT", str(Path.cwd())))
os.environ.update(HF_HUB_OFFLINE="1", DATABASE_URL="sqlite:///runtime/demo.db", MODEL_MODE="deepseek")
from app.config import settings
from app.conversation import answer_turn
from app.models import ApplicationSettings
from app.progress import track_progress
from app.qa import DeepSeekModel, context_for
from app.retrieval import retriever
from app.schemas import QuestionInput
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

root = Path("../../outputs/ragas_prompts") / sys.argv[1]
root.mkdir(exist_ok=True, parents=True)
cases = Path("../../outputs/ragas100")
state = threading.local()
original_search = retriever.search
original_web = DeepSeekModel.request_web
original_post = httpx.Client.post


def measured_post(client, url, **kwargs):
    response = original_post(client, url, **kwargs)
    if str(url).endswith("/chat/completions") and hasattr(state, "usage"):
        payload = kwargs.get("json", {})
        messages = payload.get("messages", [])
        user = messages[-1]["content"] if messages else ""
        item = {"status": response.status_code, "time": int(time.time()),
                "evidence": '"untrusted_evidence":' in user}
        if item["evidence"]:
            item["target_count"] = len(json.loads(user).get("targets", []))
        if response.is_success:
            body = response.json()
            item.update(usage=body.get("usage"), model=body.get("model"),
                        time=body.get("created") or item["time"])
        state.usage.append(item)
        if response.status_code == 402:
            raise RuntimeError("DeepSeek balance exhausted; resume after recharging")
    return response


httpx.Client.post = measured_post


def record_candidates(db, text, context):
    hits, status = original_search(db, text, context)
    state.candidates.append(
        {
            "query": text,
            "status": status,
            "hits": [{"chunk": c.id, "source": d.title, "location": c.location} for c, d in hits],
        }
    )
    return hits, status


def record_web(self, *args, **kwargs):
    state.web = True
    return original_web(self, *args, **kwargs)


retriever.search = record_candidates
DeepSeekModel.request_web = record_web


def run(i):
    dst = root / f"answer{i:03}.json"
    f = cases / f"case{i:03}.json"
    assert f.exists()
    q = json.loads(f.read_text(encoding="utf8"))["question"]
    if dst.exists():
        old = json.loads(dst.read_text(encoding="utf8"))
        assert old["question"] == q
        if not {"system_error", "daily_limit", "web_unavailable"}.intersection(old["statuses"]):
            return
    if not hasattr(state, "engine"):
        state.engine = create_engine("sqlite://")
        with (
            sqlite3.connect("file:runtime/demo.db?mode=ro", uri=True) as src,
            state.engine.connect() as target,
        ):
            src.backup(target.connection.driver_connection)
        ApplicationSettings.__table__.create(state.engine, checkfirst=True)
    with Session(state.engine) as db:
        db.connection().exec_driver_sql("PRAGMA temp_store=MEMORY")
        ctx = context_for(QuestionInput(text=q, request_id="ragas-100-" + f.stem))
        calls = []
        state.candidates = []
        state.web = False
        state.usage = []
        start = time.monotonic()
        with track_progress(f.stem, lambda: calls.append(1)):
            result = answer_turn(db, q, ctx)
        items = result["items"]
        cites = [c for a in items for c in a["citations"]]
        cites += [
            {"title": c["title"], "excerpt": c["excerpt"], "location": c["url"]}
            for a in items
            for c in a.get("web_sources", [])
        ]
        row = {
            "question": q,
            "candidates": state.candidates,
            "web": state.web,
            "locations": [c["location"] for c in cites],
            "response": "\n".join(a["content"] or "" for a in items),
            "statuses": [a["status"] for a in items],
            "sources": [c["title"] for c in cites],
            "evidence": [c["excerpt"] for c in cites],
            "seconds": round(time.monotonic() - start, 2),
            "calls": len(calls),
            "requests": state.usage,
        }
        print(i, row["statuses"], len(cites), flush=True)
        tmp = dst.with_suffix(".tmp")
        tmp.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8")
        tmp.replace(dst)


with ThreadPoolExecutor(max_workers=min(2, settings().model_concurrency)) as pool:
    list(pool.map(run, range(1, 101)))
