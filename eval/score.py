"""GARIM 평가셋 채점 스크립트.

평가셋(JSONL)의 문서를 API `/mask`로 보내고, 응답 `entities`를 정답과 비교해
항목별 재현율(1순위)·정밀도를 계산합니다. 기준: docs/api-spec.md 7절.

    # API로 채점 (로컬 모드 API 권장: S3_BUCKET 비움)
    python eval/score.py --data ~/eval/eval_A_v1.jsonl --name v0-A --out eval/results/v0-A.json

    # 저장해 둔 예측으로 다시 채점 (API 호출 없음)
    python eval/score.py --data ~/eval/eval_A_v1.jsonl --pred eval/results/v0-A.pred.jsonl

평가셋 JSONL 한 줄: {"id", "text", "entities": [{type,start,end}], "ignore": [{type,start,end}]}
결과 파일에는 문서 id·type·위치·숫자만 들어가고 **문장 원문은 넣지 않습니다.**
표준 라이브러리만 사용합니다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

TYPES = ["NAME", "ADDRESS", "RRN", "PHONE", "EMAIL", "ACCOUNT"]
REGEX_TYPES = {"RRN", "PHONE", "EMAIL", "ACCOUNT"}
TARGET = {t: (0.98 if t in REGEX_TYPES else 0.85) for t in TYPES}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# ---------------------------------------------------------------- 구간 계산

def merge(spans):
    """(start, end) 목록을 정렬해 겹치거나 맞닿은 구간끼리 합친다."""
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def overlaps(a, b):
    return a[0] < b[1] and b[0] < a[1]


def covered(gold, merged):
    """합친 예측 구간 중 하나가 정답 구간을 빠짐없이 덮는가."""
    return any(s <= gold[0] and gold[1] <= e for s, e in merged)


def score_doc(gold, pred, ignore=()):
    """문서 하나 채점.

    gold, pred, ignore: [{"type", "start", "end"}, ...]
    반환: (type별 Counter, 오류 목록)
      Counter 키: gold, tp_gold(덮인 정답), pred, tp_pred(맞은 예측), fp, ignored
      오류 kind:
        miss       같은 type 예측이 정답과 전혀 안 겹침
        partial    같은 type 예측이 겹치지만 다 덮지 못함
        wrong_type 다른 type 예측이 정답을 덮음 (예: 계좌를 PHONE으로)
        false_pos  정답이 없는 곳을 가림 (precision 감점)
        fp_type    다른 type 정답 자리를 이 type으로 가림
    """
    stats = defaultdict(Counter)
    errors = []
    pred_by = defaultdict(list)
    for p in pred:
        pred_by[p["type"]].append((p["start"], p["end"]))
    merged_by = {t: merge(v) for t, v in pred_by.items()}
    all_merged = merge([(p["start"], p["end"]) for p in pred])

    # 재현율: 정답 하나씩
    for g in gold:
        t, span = g["type"], (g["start"], g["end"])
        stats[t]["gold"] += 1
        if covered(span, merged_by.get(t, [])):
            stats[t]["tp_gold"] += 1
            continue
        if any(overlaps(span, p) for p in pred_by.get(t, [])):
            kind = "partial"
        elif covered(span, all_merged):
            kind = "wrong_type"
        else:
            kind = "miss"
        got = sorted({p["type"] for p in pred if overlaps(span, (p["start"], p["end"]))} - {t})
        errors.append({"kind": kind, "type": t, "start": span[0], "end": span[1], "pred_types": got})

    # 정밀도: 예측 하나씩
    for p in pred:
        t, span = p["type"], (p["start"], p["end"])
        same = any(g["type"] == t and overlaps(span, (g["start"], g["end"])) for g in gold)
        if same:
            stats[t]["pred"] += 1
            stats[t]["tp_pred"] += 1
            continue
        if any(overlaps(span, (i["start"], i["end"])) for i in ignore):
            stats[t]["ignored"] += 1  # 법인등록번호 등: 맞음도 틀림도 아님
            continue
        stats[t]["pred"] += 1
        stats[t]["fp"] += 1
        other = sorted({g["type"] for g in gold if overlaps(span, (g["start"], g["end"]))})
        errors.append({"kind": "fp_type" if other else "false_pos", "type": t,
                       "start": span[0], "end": span[1], "gold_types": other})
    return stats, errors


def summarize(stats):
    """type별 합계 Counter → 재현율·정밀도 표."""
    rows = {}
    for t in TYPES + ["ALL"]:
        c = stats.get(t, Counter())
        rows[t] = {
            "gold": c["gold"],
            "tp_gold": c["tp_gold"],
            "recall": round(c["tp_gold"] / c["gold"], 4) if c["gold"] else None,
            "pred": c["pred"],
            "tp_pred": c["tp_pred"],
            "precision": round(c["tp_pred"] / c["pred"], 4) if c["pred"] else None,
            "ignored": c["ignored"],
        }
        if t in TARGET:
            r = rows[t]["recall"]
            rows[t]["target"] = TARGET[t]
            rows[t]["pass"] = None if r is None else r >= TARGET[t]
    return rows


def valid_pred(e, n):
    """예측 하나가 올바른 모양인가: 알려진 type, 0 <= start < end <= 글자 수."""
    try:
        return e["type"] in TYPES and 0 <= e["start"] < e["end"] <= n
    except (KeyError, TypeError):
        return False


def score_all(docs, preds):
    """docs: 평가셋 문서 목록, preds: {id: entities}. 결과 dict 반환.

    예측이 없는 문서(missing)와 모양이 잘못된 예측(invalid)은 따로 세어 경고한다.
    잘못된 예측은 채점에서 빼고, 예측이 없는 문서는 '아무것도 못 가림'으로 채점한다.
    """
    total = defaultdict(Counter)
    errors, missing, invalid = [], [], []
    for d in docs:
        if d["id"] not in preds:
            missing.append(d["id"])
        n = len(d["text"]) if "text" in d else float("inf")
        pred = []
        for e in preds.get(d["id"], []):
            if valid_pred(e, n):
                pred.append(e)
            else:
                invalid.append({"id": d["id"], "pred": e})
        st, errs = score_doc(d["entities"], pred, d.get("ignore", []))
        for t, c in st.items():
            total[t].update(c)
            total["ALL"].update(c)
        errors += [{"id": d["id"], **e} for e in errs]
    kinds = Counter((e["type"], e["kind"]) for e in errors)
    by_type = defaultdict(dict)
    for (t, k), n in sorted(kinds.items()):
        by_type[t][k] = n
    return {"scores": summarize(total), "error_counts": dict(by_type), "errors": errors,
            "missing_pred": missing, "invalid_pred": invalid}


# ---------------------------------------------------------------- 입출력

def read_jsonl(path):
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


API_KEY = os.environ.get("GARIM_API_KEY", "")  # 로컬은 보통 비움(키 검사 꺼짐). 켜 둔 서버면 같은 키
RETRY_HTTP = {0, 429, 500, 502, 503, 504}  # 연결 실패·과부하·모델 적재 중·일시 오류는 다시 보냄. 422 등은 입력 문제라 안 보냄


def http_json(url, body=None, timeout=60):
    """(HTTP 상태, JSON 본문, Retry-After 초) 반환. 본문이 JSON이 아니면 {} (명세 v0.3 5절: ALB·WAF 응답)."""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if API_KEY:
        headers["X-API-Key"] = API_KEY
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            parsed = json.loads(r.read().decode("utf-8"))
            return r.status, parsed if isinstance(parsed, dict) else {}, None
    except urllib.error.HTTPError as e:
        retry_after = e.headers.get("Retry-After")
        try:
            retry_after = float(retry_after) if retry_after else None
        except ValueError:
            retry_after = None
        try:
            parsed = json.loads(e.read().decode("utf-8"))
        except ValueError:
            parsed = {}
        return e.code, parsed if isinstance(parsed, dict) else {}, retry_after
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, {"error": {"code": "CONNECTION_ERROR"}}, None  # 서버 꺼짐·시간 초과·응답 깨짐


def check_api(api, allow_remote):
    host = urllib.parse.urlparse(api).hostname or ""
    if host not in LOCAL_HOSTS and not allow_remote:
        sys.exit(
            f"[중단] {api} 는 로컬 API가 아닙니다. 배포 서버는 S3 masked/에 평가셋 문장을 저장하므로\n"
            "로컬 모드(S3_BUCKET 비움)로 띄운 API로 채점하세요. 꼭 필요하면 --allow-remote."
        )
    for _ in range(60):  # 모델 적재 대기 (최대 약 120초)
        code, body, _ = http_json(api.rstrip("/") + "/health", timeout=5)
        if code == 0:
            sys.exit(f"[중단] {api}/health 연결 실패 (API가 켜져 있나요?)")
        if code == 200:
            return body
        time.sleep(2)
    sys.exit("[중단] /health 가 120초 동안 200이 아닙니다 (모델 적재 중?)")


def predict(api, docs, retries=5, wait=2):
    # 200이 아닌 일시 오류는 빈 예측으로 세지 않고 다시 보냄 (api/README "채점할 때")
    """문서마다 /mask 호출. {id: entities}, model_version, latency 목록 반환."""
    url = api.rstrip("/") + "/mask"
    preds, versions, lat, failed = {}, Counter(), [], []
    for i, d in enumerate(docs, 1):
        for _ in range(retries):
            code, body, retry_after = http_json(url, {"text": d["text"]})
            if code not in RETRY_HTTP:
                break
            time.sleep(min(retry_after or wait, 30))
        if code != 200 or body.get("status") != "SUCCESS":
            err = (body.get("error") or {}).get("code")
            failed.append({"id": d["id"], "http": code, "code": err})
            preds[d["id"]] = []
            continue
        preds[d["id"]] = [{k: e[k] for k in ("type", "start", "end")} for e in body["entities"]]
        versions[body.get("model_version")] += 1
        if isinstance(body.get("latency_ms"), (int, float)):
            lat.append(body["latency_ms"])
        print(f"\r  /mask {i}/{len(docs)}", end="", file=sys.stderr)
    print(file=sys.stderr)
    return preds, versions, lat, failed


def print_table(name, scores):
    print(f"\n### {name}\n")
    print("| type | 정답 | 재현율 | 목표 | 정밀도 | 무시 |")
    print("| --- | ---: | ---: | :---: | ---: | ---: |")
    fmt = lambda x: "-" if x is None else f"{x:.3f}"
    for t in TYPES + ["ALL"]:
        r = scores[t]
        mark = "" if t == "ALL" or r["pass"] is None else ("✅" if r["pass"] else "❌")
        tgt = f"≥{r['target']:.2f} {mark}" if t != "ALL" else ""
        print(f"| {t} | {r['gold']} | {fmt(r['recall'])} | {tgt} | {fmt(r['precision'])} | {r['ignored']} |")


def main(argv=None):
    ap = argparse.ArgumentParser(description="GARIM 평가셋 채점 (명세 7절)")
    ap.add_argument("--data", required=True, help="평가셋 JSONL 경로 (git 밖)")
    ap.add_argument("--api", default=os.environ.get("GARIM_API_URL", "http://localhost:8000"))
    ap.add_argument("--pred", help="저장된 예측 JSONL로 채점 (API 호출 안 함)")
    ap.add_argument("--save-pred", help="API 예측을 JSONL로 저장 (id·위치만)")
    ap.add_argument("--name", help="결과 이름 (예: v0-A)")
    ap.add_argument("--out", help="결과 JSON 저장 경로")
    ap.add_argument("--allow-remote", action="store_true", help="로컬이 아닌 API 허용")
    a = ap.parse_args(argv)

    docs = read_jsonl(a.data)
    with open(os.path.expanduser(a.data), "rb") as f:
        data_sha = hashlib.sha256(f.read()).hexdigest()
    meta = {"name": a.name or os.path.basename(a.data), "data": os.path.basename(a.data),
            "data_sha256": data_sha, "docs": len(docs)}

    if a.pred:
        preds = {r["id"]: r["entities"] for r in read_jsonl(a.pred)}
        meta["source"] = "pred-file"
    else:
        health = check_api(a.api, a.allow_remote)
        preds, versions, lat, failed = predict(a.api, docs)
        meta.update(source="api", model_version=health.get("model_version"),
                    model_sha256=health.get("model_sha256"), response_versions=dict(versions),
                    failed=failed)
        if lat:
            lat.sort()
            meta["latency_ms"] = {"p50": lat[len(lat) // 2], "p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))]}
        if failed:
            print(f"[경고] /mask 실패 {len(failed)}건 (예측 없음으로 채점): {failed[:5]}", file=sys.stderr)
        if set(versions) - {health.get("model_version")}:
            print(f"[경고] /health 버전({health.get('model_version')})과 응답 버전{dict(versions)}이 다릅니다", file=sys.stderr)
        if a.save_pred:
            with open(a.save_pred, "w", encoding="utf-8") as f:
                for d in docs:
                    f.write(json.dumps({"id": d["id"], "entities": preds[d["id"]]}, ensure_ascii=False) + "\n")

    result = {"meta": meta, **score_all(docs, preds)}
    print(f"평가셋 {meta['data']} sha256 {data_sha[:12]}… ({len(docs)}건)")
    if a.pred:  # API로 받은 경우 실패분은 이미 빈 예측으로 들어 있음
        if result["missing_pred"]:
            print(f"[경고] 예측 파일에 없는 문서 {len(result['missing_pred'])}건 (못 가림으로 채점)", file=sys.stderr)
    if result["invalid_pred"]:
        print(f"[경고] 모양이 잘못된 예측 {len(result['invalid_pred'])}건은 채점에서 뺐습니다", file=sys.stderr)
    print_table(meta["name"], result["scores"])
    if result["error_counts"]:
        print("\n오류 유형:", json.dumps(result["error_counts"], ensure_ascii=False))
    if a.out:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"\n저장: {a.out}")
    return result


def has_problem(result):
    """실패·누락·잘못된 예측이 있으면 True (점수를 그대로 믿으면 안 됨)."""
    m = result["meta"]
    missing = result["missing_pred"] if m.get("source") == "pred-file" else []
    return bool(m.get("failed") or missing or result["invalid_pred"])


if __name__ == "__main__":
    sys.exit(1 if has_problem(main()) else 0)
