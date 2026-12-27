"""Build an offline paired report. Scores and judge traces remain local."""

import json
from pathlib import Path

root = Path("outputs/ragas_compare")


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def details(side, i):
    data = read(root / f"{side}{i:03}.json")
    assert len(data["scores"]) == 24
    judgments = {}
    for metric in ("Faithfulness", "FactualCorrectness", "LLMContextRecall"):
        judgments[metric] = [
            read(root / "judge" / (k + ".json"))["answer"]
            for k in data["traces"][metric]
        ]
    return {
        "scores": data["scores"],
        "contexts": data["contexts"],
        "judgments": judgments,
        "errors": data["errors"],
    }


rows = []
for old in read(Path("outputs/ragas100/results.json")):
    i = old["id"]
    new = read(root / f"answer{i:03}.json")
    assert old["question"] == new["question"]
    rows.append(
        {
            "id": i,
            "doc": old["doc"],
            "question": old["question"],
            "reference": old["reference"],
            "source": old["source"],
            "context": old["context"],
            "original": {
                k: old[k] for k in ("recall", "precision", "faithfulness", "f1")
            },
            "before": dict(
                response=old["response"], sources=old["sources"], **details("before", i)
            ),
            "after": dict(**new, **details("after", i)),
        }
    )
assert len(rows) == len({r["question"] for r in rows}) == 100
assert len({r["source"] for r in rows}) == 14
for i, holiday in [(32, "中秋节"), (34, "元旦"), (36, "妇女节"), (37, "劳动节")]:
    assert holiday in rows[i - 1]["after"]["response"]
    assert holiday in rows[i - 1]["after"]["evidence"][0]
template = Path(__file__).with_name("compare.html").read_text(encoding="utf8")
page = template.replace(
    "/*DATA*/", json.dumps(rows, ensure_ascii=False).replace("<", r"\u003c")
)
(root / "Ragas-100-对比报告.html").write_text(page, encoding="utf8")
for k in rows[0]["before"]["scores"]:
    pairs = [(r["before"]["scores"][k], r["after"]["scores"][k]) for r in rows]
    valid = [p for p in pairs if None not in p]
    print(k, len(valid), *[round(sum(col) / len(col), 4) for col in zip(*valid)])
