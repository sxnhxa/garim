"""score.py 결과 JSON 여러 개를 하나의 점수표(마크다운)로 묶습니다.

    python eval/compare.py eval/results/v0-A.json eval/results/baseline-A.json eval/results/v1-A.json

이슈 #13 (v0 · 기준선 · v1 × 평가셋 A·B) 표 작성용. 문장 원문은 다루지 않습니다.
"""

import json
import sys

from score import TARGET, TYPES


def main(paths):
    results = [json.load(open(p, encoding="utf-8")) for p in paths]
    names = [r["meta"]["name"] for r in results]
    fmt = lambda x: "-" if x is None else f"{x:.3f}"

    for metric, label in (("recall", "재현율 (1순위)"), ("precision", "정밀도")):
        print(f"\n### {label}\n")
        print("| type | 목표 | " + " | ".join(names) + " |")
        print("| --- | :---: |" + " ---: |" * len(names))
        for t in TYPES + ["ALL"]:
            tgt = f"≥{TARGET[t]:.2f}" if metric == "recall" and t in TARGET else ""
            cells = []
            for r in results:
                v = r["scores"][t][metric]
                ok = metric == "recall" and t in TARGET and v is not None
                cells.append(fmt(v) + ((" ✅" if v >= TARGET[t] else " ❌") if ok else ""))
            print(f"| {t} | {tgt} | " + " | ".join(cells) + " |")

    print("\n### 오류 유형 개수\n")
    print("| 결과 | " + " | ".join(TYPES) + " |")
    print("| --- |" + " --- |" * len(TYPES))
    for r in results:
        ec = r.get("error_counts", {})
        cells = [", ".join(f"{k} {n}" for k, n in ec.get(t, {}).items()) or "-" for t in TYPES]
        print(f"| {r['meta']['name']} | " + " | ".join(cells) + " |")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
