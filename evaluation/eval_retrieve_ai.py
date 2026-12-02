# 후보 뽑기 + AI 확인 전체 흐름 평가: 제보마다 글자 유사도 상위 5개를 기준 없이 뽑아 AI에게 묻고, 진짜 중복이 '추천'으로 뜨는지 잼 (실제 Firefox 중복 버그)
import json
import os
import random
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor

EVAL = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(EVAL)
sys.path.insert(0, BASE)
sys.path.insert(0, EVAL)
from analysis import analyzer  # noqa: E402
from eval_real import load_dupes  # noqa: E402
from storage.database import bigrams, jaccard  # noqa: E402

TOP, TH = 5, 0.45


def grade(sim, out):
    # 서비스와 같은 규칙: 같음(높음·중간)=추천 / 글자 유사도가 기준 이상이면 다름(높음)만 숨기고 나머지 참고 / 기준 미만은 추천 아니면 숨김
    if out.get("same") and out.get("confidence") in ("높음", "중간"):
        return "추천"
    if sim >= TH and not (out.get("same") is False and out.get("confidence") == "높음"):
        return "참고"
    return "숨김"


def main(n=60, seed=3):
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE, ".env"))
    from analysis.claude_cli import make_client
    client = make_client(tomllib.load(open(os.path.join(BASE, "config.toml"), "rb"))["llm"]["backend"], os.getenv("CLAUDE_API_KEY", "").strip())
    rows = load_dupes()
    for r in rows:
        r["bg"] = bigrams(r["report"])
    size = {}
    for r in rows:
        size[r["cluster"]] = size.get(r["cluster"], 0) + 1
    picks = random.Random(seed).sample([r for r in rows if size[r["cluster"]] > 1], n)
    jobs = []
    for r in picks:
        ranked = sorted(((jaccard(r["bg"], x["bg"]), x) for x in rows if x is not r), key=lambda t: -t[0])[:TOP]
        jobs += [(r, sim, x) for sim, x in ranked]

    def one(job):
        r, sim, x = job
        try:
            out = analyzer.same_problem(client, r["report"], x["report"], [])
        except Exception as e:
            out = {"same": None, "confidence": None, "reasoning": str(e)[:200]}
        return r["id"], x["id"], sim, x["cluster"] == r["cluster"], out

    t = time.time()
    with ThreadPoolExecutor(5) as ex:
        res = list(ex.map(one, jobs))
    path = os.path.join(EVAL, "results", f"retrieve_ai_{time.strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(json.dumps({"a": a, "b": b, "sim": round(s, 3), "gold": g, **o}, ensure_ascii=False) + "\n" for a, b, s, g, o in res)
    by = {}
    for a, b, s, g, o in res:
        by.setdefault(a, []).append((s, g, grade(s, o)))
    in_top = sum(any(g for _, g, _ in v) for v in by.values())
    found = sum(any(g and gr == "추천" for _, g, gr in v) for v in by.values())
    old = sum(any(g and s >= TH for s, g, _ in v) for v in by.values())
    rec = [(g) for v in by.values() for _, g, gr in v if gr == "추천"]
    ref = [(g) for v in by.values() for _, g, gr in v if gr == "참고"]
    print(f"실제 Firefox 제보 {n}건 × 후보 {TOP}개 = AI 판단 {len(res)}번 · 비교 대상 {len(rows)}건 전체 · {time.time() - t:.0f}초")
    print(f"진짜 중복이 상위 {TOP}개 후보 안에 있음: {in_top}/{n} ({in_top / n:.0%})  ← 후보 뽑기 한계")
    print(f"진짜 중복이 '추천'으로 뜸: 새 방식 {found}/{n} ({found / n:.0%}) · 기존 방식(유사도 {TH} 이상만 후보) {old}/{n} ({old / n:.0%})")
    print(f"'추천' {len(rec)}개 중 진짜 중복 {sum(rec)}개 (정밀도 {sum(rec) / len(rec) if rec else 0:.0%}) · '참고' {len(ref)}개 중 진짜 중복 {sum(ref)}개")
    print(f"제보 1건당 화면 후보: 추천 {len(rec) / n:.2f}개, 참고 {len(ref) / n:.2f}개")
    print(f"결과 파일: {path}")


if __name__ == "__main__":
    main(*(int(x) for x in sys.argv[1:3]))
