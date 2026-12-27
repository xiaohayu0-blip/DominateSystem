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
        for side, run in (("old", "costold"), ("new", "nine")):
            key = f'{q["id"]:03}'
            a = load(ROOT / run / f"answer{key}.json")
            grade = load(ROOT / f"{run}{key}.json")
            assert q["question"] == a["question"] and len(grade["scores"]) == 24
            assert a["calls"] == len(a["requests"]) > 0
            candidates.append(a.pop("candidates"))
            retries = list((ROOT / run).glob(f"answer{key}.attempt*.json"))
            a["retries"] = len(retries)
            a["extra"] = [load(path)["requests"] for path in retries]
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
    failed = [(row["id"], usage([req for req in attempt if req.get("usage")])) for row in rows for attempt in row["new"]["extra"]]
    note = "未重试。" if not failed else (
        f"本次有 {len(failed)} 次作答受接口异常影响，已重试。"
        f"主表比较各题最终一轮。失败尝试另有 {sum(u['total'] for _, u in failed):,} 个已知 Token，"
        f"折合 {sum(u['fee'] for _, u in failed)/1e8:.6f} 元。"
        f"计入已知重试后新版合计 {(sum(r['new']['u']['fee'] for r in rows)+sum(u['fee'] for _,u in failed))/1e8:.6f} 元。未返回 usage 的请求无法计费核对。"
    )
    template = template.replace("/*RETRIES*/", note)
    out = ROOT / "九模块提示词100题对照.html"
    out.write_text(template.replace("/*DATA*/", payload), encoding="utf8")
    print(out)
