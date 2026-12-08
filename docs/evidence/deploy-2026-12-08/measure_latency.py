"""Fargate 처리 시간 측정 (발표 5장). Faker 가짜 문장과 漢×5,000만 보낸다. 실제 개인정보 금지.

    GARIM_API_KEY=... python measure_latency.py --url http://<ALB 주소> --runs 5 --out <폴더>

- 요청은 한 번에 하나씩(순차) 보낸다. 대기열이 섞이지 않게 하려는 것이다. ALB가 Task 2개에 번갈아 보낸다.
- 처리 = 응답의 latency_ms(검증~마스킹 끝, 명세 1절). 왕복 = 클라이언트가 잰 시간(네트워크 + 저장 S3·DynamoDB 포함).
- API 키는 환경 변수에서만 읽고 출력·저장하지 않는다. 결과 파일에 ALB 주소는 넣지 않는다.
"""
import argparse
import json
import os
import random
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from faker import Faker

KST = timezone(timedelta(hours=9))
# api/README "ECS·Fargate에 올릴 때": docker --cpus=1 --memory=2g 실측
LOCAL = {"300자": 0.13, "1,000자": 0.55, "2,000자": 1.1, "5,000자": 3.2, "5,000자 최악(한자만)": 8.0}


def make_text(n: int, fake: Faker, rng: random.Random) -> str:
    """api/loadtest/locustfile.py와 같은 방식의 가짜 계약서 문장"""
    parts, size = [], 0
    while size < n:
        part = rng.choice((
            f"계약자 {fake.name()}의 연락처는 {fake.phone_number()}입니다.",
            f"주소는 {fake.address()}입니다.",
            f"자료는 {fake.email()}로 보내 주세요.",
            fake.sentence(),
        ))
        parts.append(part)
        size += len(part) + 1
    return " ".join(parts)[:n]


def post(url: str, key: str, text: str) -> dict:
    req = urllib.request.Request(url.rstrip("/") + "/mask", data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json", "X-API-Key": key}, method="POST")
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=70) as resp:
            body, status = json.loads(resp.read()), resp.status
    except urllib.error.HTTPError as e:
        body, status = json.loads(e.read() or b"{}"), e.code
    rt = time.perf_counter() - start
    return {"at": datetime.now(KST).isoformat(timespec="seconds"), "status": status, "roundtrip_s": round(rt, 3),
            "latency_ms": body.get("latency_ms"), "request_id": body.get("request_id"),
            "error": (body.get("error") or {}).get("code")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    key = os.environ.get("GARIM_API_KEY", "")
    if not key:
        raise SystemExit("GARIM_API_KEY 환경 변수가 비어 있습니다")

    fake, rng = Faker("ko_KR"), random.Random(0)
    Faker.seed(0)
    inputs = {"300자": make_text(300, fake, rng), "1,000자": make_text(1000, fake, rng),
              "2,000자": make_text(2000, fake, rng), "5,000자": make_text(5000, fake, rng),
              "5,000자 최악(한자만)": "漢" * 5000}

    started = datetime.now(KST)
    print(f"시작 {started:%Y-%m-%d %H:%M:%S} KST, 길이마다 {a.runs}번 + 워밍업 1번, 순차")
    warm = post(a.url, key, inputs["300자"])
    print(f"워밍업: HTTP {warm['status']} {warm['error'] or ''}")
    if warm["status"] != 200:
        raise SystemExit("워밍업 실패. 주소·키·허용 IP를 확인")

    results = {}
    for name, text in inputs.items():
        rows = []
        for i in range(a.runs):
            r = post(a.url, key, text)
            rows.append(r)
            print(f"  {name:<14} #{i + 1}: HTTP {r['status']} 처리 {r['latency_ms']}ms 왕복 {r['roundtrip_s']}s {r['error'] or ''}")
        results[name] = {"chars": len(text), "rows": rows}

    lines = ["| 입력 | 로컬 (docker 1 vCPU) | Fargate 처리 중간값 | 처리 최소~최대 | 왕복 중간값 | 왕복−처리 (저장+네트워크) 최대 | 성공/시도 |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    worst_proc, worst_extra = 0.0, 0.0
    for name, r in results.items():
        ok = [x for x in r["rows"] if x["status"] == 200 and x["latency_ms"] is not None]
        if not ok:
            lines.append(f"| {name} | {LOCAL[name]}초 | 실패 | | | | 0/{len(r['rows'])} |")
            continue
        proc = [x["latency_ms"] / 1000 for x in ok]
        rt = [x["roundtrip_s"] for x in ok]
        extra = max(x["roundtrip_s"] - x["latency_ms"] / 1000 for x in ok)
        worst_proc, worst_extra = max(worst_proc, max(proc)), max(worst_extra, extra)
        r["summary"] = {"proc_median_s": round(statistics.median(proc), 3), "proc_min_s": round(min(proc), 3),
                        "proc_max_s": round(max(proc), 3), "roundtrip_median_s": round(statistics.median(rt), 3),
                        "extra_max_s": round(extra, 3)}
        s = r["summary"]
        lines.append(f"| {name} | {LOCAL[name]}초 | **{s['proc_median_s']:.2f}초** | {s['proc_min_s']:.2f}~{s['proc_max_s']:.2f}초 "
                     f"| {s['roundtrip_median_s']:.2f}초 | {s['extra_max_s']:.2f}초 | {len(ok)}/{len(r['rows'])} |")
    q = 4
    budget = (q + 1) * worst_proc + worst_extra
    lines += ["", f"측정: {started:%Y-%m-%d %H:%M} KST, Fargate 1 vCPU·2GB, MAX_QUEUE=4, 순차 요청(동시 1), 길이마다 {a.runs}번",
              f"대기 상한 확인: (4+1) × 최악 처리 {worst_proc:.2f}초 + 최악 저장·네트워크 {worst_extra:.2f}초 = **{budget:.1f}초** "
              f"{'< 60초 OK' if budget < 60 else '≥ 60초 → MAX_QUEUE를 낮춰야 함'}"]
    table = "\n".join(lines)
    print("\n" + table)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = f"{started:%H%M}"
    (out / f"latency-{stamp}.json").write_text(json.dumps({"started_kst": started.isoformat(timespec="seconds"),
                                                          "runs": a.runs, "results": results}, ensure_ascii=False, indent=2))
    (out / f"latency-{stamp}.md").write_text(table + "\n")
    print(f"\n저장: {out}/latency-{stamp}.json, .md")


if __name__ == "__main__":
    main()
