# 같은 문제 묶기 후보 평가: 이슈 연결 평가셋(정답 이슈)과 실제 LLM 연결 결과(runs)로 후보 규칙의 정확도를 잼 (LLM 새 호출 없음, 실행 오류 건은 연결 없음으로 봄)
import itertools
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from storage.database import bigrams, jaccard  # noqa: E402

EVAL = os.path.dirname(os.path.abspath(__file__))
SETS = [("link_large.jsonl", "link_v4_20261125_094806.jsonl"), ("link_large_holdout.jsonl", "link_v4_20261125_095417.jsonl")]


def load(name):
    return [json.loads(x) for x in open(name, encoding="utf-8") if x.strip()]


rows = []
for ds, run in SETS:
    pred = {x["id"]: x.get("pred") or {} for x in load(os.path.join(EVAL, "results", "runs", run))}
    for x in load(os.path.join(EVAL, "datasets", ds)):
        rows.append({"id": x["id"], "text": x["report"], "label": x["label"], "bg": bigrams(x["report"]),
                     "gold": {l["id"] for l in x["links"]}, "pred": {k for k, v in pred[x["id"]].items() if v == "확정"},
                     "gold_conf": {l["id"] for l in x["links"] if l["status"] == "확정"}})


def rule(a, b, links, th):
    # 서비스 group_candidates와 같은 규칙: 같은 확정 이슈가 있으면 후보, 없으면 같은 분류 + 문장 유사도 th 이상
    if a[links] & b[links]:
        return "이슈"
    return "문장" if a["label"] == b["label"] and jaccard(a["bg"], b["bg"]) >= th else None


def evaluate(links, th, show=0):
    tp = fp_diff = fp_unk = fn = 0
    by = {"이슈": [0, 0], "문장": [0, 0]}
    bad = []
    for a, b in itertools.combinations(rows, 2):
        same = bool(a["gold"] & b["gold"])
        known = bool(a["gold"]) and bool(b["gold"])  # 둘 다 정답 이슈가 있어야 같은지 다른지 판정 가능
        got = rule(a, b, links, th)
        if got and same:
            tp += 1
            by[got][0] += 1
        elif got and known:
            fp_diff += 1
            by[got][1] += 1
            bad.append((got, a, b))
        elif got:
            fp_unk += 1
        elif same:
            fn += 1
    prec = tp / (tp + fp_diff) if tp + fp_diff else 0
    rec = tp / (tp + fn) if tp + fn else 0
    for got, a, b in bad[:show]:
        print(f"   ✗ [{got}] {a['id']} {sorted(a['gold'])} \"{a['text'][:40]}\"\n          {b['id']} {sorted(b['gold'])} \"{b['text'][:40]}\"")
    return prec, rec, tp, fp_diff, fp_unk, fn, by


if __name__ == "__main__":
    pairs = len(rows) * (len(rows) - 1) // 2
    same = sum(bool(a["gold"] & b["gold"]) for a, b in itertools.combinations(rows, 2))
    print(f"제보 {len(rows)}건, 쌍 {pairs}개, 정답상 같은 문제 쌍 {same}개\n")
    print("1) 서비스 규칙 그대로 (LLM 확정 연결 + 문장 유사도 0.45)")
    p, r, tp, fd, fu, fn, by = evaluate("pred", 0.45, show=8)
    print(f"   정밀도 {p:.1%} (후보 중 진짜 같은 문제)  재현율 {r:.1%} (같은 문제 중 후보로 뜬 비율)")
    print(f"   맞은 후보 {tp} · 다른 문제를 후보로 {fd} · 판정 불가(정답 이슈 없는 쌍) {fu} · 놓친 쌍 {fn}")
    print(f"   근거별 [맞음, 틀림]: 같은 이슈 {by['이슈']}, 문장 유사도 {by['문장']}\n")
    print("2) LLM 대신 정답 연결을 썼다면 (규칙 자체의 한계)")
    p, r, tp, fd, fu, fn, by = evaluate("gold_conf", 0.45)
    print(f"   정밀도 {p:.1%}  재현율 {r:.1%}  근거별 [맞음, 틀림]: 같은 이슈 {by['이슈']}, 문장 유사도 {by['문장']}\n")
    print("3) 문장 유사도 기준값별 (LLM 연결 사용)")
    for th in (0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.7, 1.01):
        p, r, tp, fd, fu, fn, by = evaluate("pred", th)
        print(f"   {th:<4} 정밀도 {p:.1%} 재현율 {r:.1%} · 문장 근거 [맞음 {by['문장'][0]}, 틀림 {by['문장'][1]}] · 판정 불가 후보 {fu}")
