"""Render the three formal-entry replays as a self-contained HTML report."""

import json
from pathlib import Path

ROOT = Path("outputs/ragas_prompts")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def collect():
    cases = read(Path("outputs/ragas100/results.json"))
    assert len(cases) == 100
    rows = []
    for case in cases:
        i = case["id"]
        row = {key: case[key] for key in ("id", "doc", "source", "question", "reference")}
        for side in ("before", "after", "third"):
            answer = ROOT / side / f"answer{i:03}.json"
            grade = ROOT / f"{side}{i:03}.json"
            if answer.exists() and grade.exists():
                reply = read(answer)
                assert reply["question"] == case["question"]
                scores = read(grade)
                if len(scores["scores"]) != 24:
                    continue
                row[side] = {**reply, "scores": scores["scores"], "errors": scores["errors"]}
        rows.append(row)
    return rows


if __name__ == "__main__":
    rows = collect()
    if len({row["id"] for row in rows}) != 100:
        raise ValueError("Duplicate question IDs")
    for row in rows:
        for side in ("before", "after", "third"):
            if side not in row or row[side]["scores"].keys() != row["before"]["scores"].keys():
                raise ValueError(f"Incomplete run: {side} / {row['id']}")
    template = Path(__file__).with_name("conversation_report.html").read_text(encoding="utf-8")
    payload = json.dumps(rows, ensure_ascii=False, allow_nan=False).replace("<", r"\u003c")
    (ROOT / "正式对话100题三轮对比.html").write_text(template.replace("/*DATA*/", payload), encoding="utf-8")
    print("100 questions, 3 runs, 24 metrics")
