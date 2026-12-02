# 4번 사전 시험: LLM에게 "두 제보가 같은 문제인가"를 묻는 확인 단계가 실제 Firefox 중복 버그에서 쓸 만한지 측정 (서비스 코드는 아직 바꾸지 않음)
import itertools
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
from analysis import analyzer  # noqa: E402
from storage.database import bigrams, jaccard  # noqa: E402

sys.path.insert(0, EVAL)
from eval_real import load_dupes  # noqa: E402

PROMPT, SCHEMA = analyzer.SAME_PROMPT, analyzer.SCHEMA_SAME


def load(name):
    return [json.loads(x) for x in open(os.path.join(EVAL, "datasets", "real", name), encoding="utf-8") if x.strip()]


def build_pairs(n_pos, n_neg, seed=1):
    # 양성: 실제 중복 쌍 / 음성: 글자 유사도가 가장 높은 "다른 문제" 쌍 (지금 규칙이 틀리는 어려운 경우), 한 제보가 음성 쌍에 너무 많이 들어가지 않게 제한
    rows = load_dupes()
    for r in rows:
        r["bg"] = bigrams(r["report"])
    pos, neg = [], []
    for a, b in itertools.combinations(rows, 2):
        (pos if a["cluster"] == b["cluster"] else neg).append((jaccard(a["bg"], b["bg"]), a, b))
    rng = random.Random(seed)
    pos = rng.sample(pos, min(n_pos, len(pos)))
    neg.sort(key=lambda x: -x[0])
    used, hard = {}, []
    for v, a, b in neg:
        if used.get(a["id"], 0) < 2 and used.get(b["id"], 0) < 2:
            hard.append((v, a, b))
            used[a["id"]] = used.get(a["id"], 0) + 1
            used[b["id"]] = used.get(b["id"], 0) + 1
        if len(hard) == n_neg:
            break
    return [(True, v, a, b) for v, a, b in pos] + [(False, v, a, b) for v, a, b in hard]


def main(n_pos=100, n_neg=100):
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE, ".env"))
    from analysis.claude_cli import make_client
    cfg = tomllib.load(open(os.path.join(BASE, "config.toml"), "rb"))
    client = make_client(cfg.get("llm", {}).get("backend", "api"), os.getenv("CLAUDE_API_KEY", "").strip())
    pairs = build_pairs(n_pos, n_neg)

    def one(p):
        gold, sim, a, b = p
        text = f"[제보 A]\n{a['report'][:900]}\n\n[제보 B]\n{b['report'][:900]}"
        try:
            out = analyzer.call_json(client, "같은 문제 판단", PROMPT, text, SCHEMA, [])[0]
        except Exception as e:
            out = {"same": None, "confidence": None, "reasoning": str(e)[:200]}
        return {"gold": gold, "sim": round(sim, 3), "a": a["url"], "b": b["url"], **out}

    t = time.time()
    with ThreadPoolExecutor(5) as ex:
        res = list(ex.map(one, pairs))
    path = os.path.join(EVAL, "results", f"real_same_problem_{time.strftime('%Y%m%d_%H%M%S')}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in res)
    ok = [r for r in res if r["same"] is not None]
    tp = sum(r["same"] and r["gold"] for r in ok)
    fp = sum(r["same"] and not r["gold"] for r in ok)
    fn = sum(not r["same"] and r["gold"] for r in ok)
    tn = sum(not r["same"] and not r["gold"] for r in ok)
    print(f"실제 Firefox 쌍 {len(res)}개 (실제 중복 {n_pos} / 글자는 비슷한데 다른 문제 {n_neg}) · 오류 {len(res) - len(ok)} · {time.time() - t:.0f}초")
    print(f"LLM '같은 문제' 판단: 정밀도 {tp / (tp + fp) if tp + fp else 0:.1%} · 재현율 {tp / (tp + fn) if tp + fn else 0:.1%} · 다른 문제를 걸러냄 {tn / (tn + fp) if tn + fp else 0:.1%}")
    print(f"   [맞음 같은 문제 {tp}, 놓침 {fn}, 다른 문제를 같다고 함 {fp}, 다른 문제 걸러냄 {tn}]")
    base_fp = sum(1 for r in res if not r["gold"] and r["sim"] >= 0.45)
    base_tp = sum(1 for r in res if r["gold"] and r["sim"] >= 0.45)
    print(f"(비교) 지금 규칙(글자 유사도 0.45 이상): 같은 문제 {base_tp}/{n_pos} 잡음, 다른 문제 {base_fp}/{n_neg}를 같다고 함")
    for c in ("높음", "중간", "낮음"):
        sub = [r for r in ok if r["confidence"] == c]
        if sub:
            print(f"   확신도 {c}: {len(sub)}쌍, 정답률 {sum(r['same'] == r['gold'] for r in sub) / len(sub):.0%}")
    for r in [r for r in ok if r["same"] and not r["gold"]][:4]:
        print(f"   ✗ 다른 문제를 같다고 함({r['confidence']}, 글자 유사도 {r['sim']}): {r['a']} / {r['b']}")
    for r in [r for r in ok if not r["same"] and r["gold"]][:3]:
        print(f"   ✗ 같은 문제를 놓침({r['confidence']}): {r['a']} / {r['b']}")
    print(f"결과 파일: {path}")


if __name__ == "__main__":
    main(*(int(x) for x in sys.argv[1:3]))
