"""Generate the offline paired benchmark report from the workspace root."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path("outputs/ragas_prompts")
BEIJING = timezone(timedelta(hours=8))


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def usage(requests):
    totals = dict(calls=0, prompt=0, hit=0, miss=0, output=0, total=0, evidence=0,
                  selections=0, searches=0, fetches=0, fee=0, cold=0)
    for req in requests:
        if req["status"] != 200:
            raise ValueError("Inspect failed requests before calculating costs")
        if req["model"] != "deepseek-flash":
            raise ValueError("Check model pricing")
        day = datetime.fromtimestamp(req["time"], BEIJING)
        if day.weekday() < 5 and (9 <= day.hour < 12 or 14 <= day.hour < 18):
            factor = 2  # Check statutory holidays before using weekday peak prices.
        else:
            factor = 1
        u = req["usage"]
        hit, miss = u["prompt_cache_hit_tokens"], u["prompt_cache_miss_tokens"]
        output = u["completion_tokens"]
        assert hit + miss == u["prompt_tokens"] and hit + miss + output == u["total_tokens"]
        totals["prompt"] += hit + miss
        totals["hit"] += hit
        totals["miss"] += miss
        totals["output"] += output
        totals["total"] += u["total_tokens"]
        totals["calls"] += 1
        if req["evidence"]:
            totals["evidence"] += hit + miss
            totals["selections"] += 1
        tools = u.get("server_tool_use", {})
        totals["searches"] += tools.get("tool_search", 0)
        totals["fetches"] += tools.get("tool_fetch", 0)
        totals["fee"] += factor * (hit * 2 + miss * 100 + output * 400)
        totals["cold"] += factor * ((hit + miss) * 100 + output * 400)
    return totals


def collect():
    cases = load(Path("outputs/ragas100/results.json"))
    assert len(cases) == len({q["question"] for q in cases}) == 100
    rows = []
    for q in cases:
        row = {k: q[k] for k in ("id", "question", "reference", "source", "doc")}
        candidates = []
        for side in ("old", "new"):
            key = f'{q["id"]:03}'
            a = load(ROOT / ("cost" + side) / f"answer{key}.json")
            grade = load(ROOT / f"cost{side}{key}.json")
            assert q["question"] == a["question"] and len(grade["scores"]) == 24
            assert a["calls"] == len(a["requests"]) > 0
            candidates.append(a.pop("candidates"))
            row[side] = {**a, "u": usage(a["requests"]), "scores": grade["scores"],
                         "missing": list(grade["errors"])}
        assert row["old"]["scores"].keys() == row["new"]["scores"].keys()
        row["same"] = candidates[0] == candidates[1] and bool(candidates[0])
        rows.append(row)
    return rows


if __name__ == "__main__":
    rows = collect()
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf8")
    payload = json.dumps(rows, ensure_ascii=False, allow_nan=False).replace("<", r"\u003c")
    dates = {datetime.fromtimestamp(req["time"], BEIJING).date()
             for row in rows for side in ("old", "new") for req in row[side]["requests"]}
    dates_text = "、".join(str(d) for d in sorted(dates))
    template = template.replace("/*DATES*/", dates_text)
    out = ROOT / "检索优化100题质量与费用对比.html"
    out.write_text(template.replace("/*DATA*/", payload), encoding="utf8")
    print(out)
