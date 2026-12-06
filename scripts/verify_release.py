"""배포 전 검증 (#18): manifest가 실제 상태와 맞는지 확인하고, FAIL이 하나라도 있으면 종료 코드 1.

  PASS인 버전만 배포한다(todo 5절). 배포 뒤에는 --health-url로 떠 있는 모델까지 대조한다.

검사
  git      커밋이 origin/main에 있음
  model    manifest의 모델 sha256 = 그 커밋의 api/model-v1.sha256 = S3 models/pii-ner/v1/SHA256SUMS
  image    ECR에 그 digest가 있고, 태그가 같은 digest를 가리킴
  scan     ECR 스캔 완료, CRITICAL 0 (HIGH는 경고)
  taskdef  (있으면) 이미지를 digest로 고정, MODEL_VERSION, 1 vCPU·2GB, API_KEY는 SSM /garim/api-key,
           S3_BUCKET 있음, initProcessEnabled, 헬스 체크, 역할 이름, MAX_QUEUE 1~4
  health   (--health-url) /health의 model_version·model_sha256 = manifest

사용:
  AWS_PROFILE=garim python scripts/verify_release.py releases/<태그>.json [--health-url http://<ALB 주소>] [--write]
  --write: 결과를 manifest의 "verification"에 기록 (증빙용)
"""
import argparse
import json
import sys
import urllib.request
from datetime import datetime, timezone

from release_lib import (API_KEY_PARAM, ECR_REPO, EXEC_ROLE, MODEL_PREFIX, MODEL_SUMS, ROOT, TASK_ROLE, dump, git,
                         git_ok, load_env, parse_sums, scan_result, session)

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"


class Checks:
    def __init__(self):
        self.rows = []

    def add(self, name, status, detail=""):
        self.rows.append({"check": name, "status": status, "detail": detail})

    def ok(self, name, cond, detail_ok="", detail_fail=""):
        self.add(name, PASS if cond else FAIL, detail_ok if cond else detail_fail)

    @property
    def failed(self):
        return any(r["status"] == FAIL for r in self.rows)


def check_git(c, m):
    commit = m["git"]["commit"]
    git("fetch", "-q", "origin", "main")
    c.ok("git: origin/main에 있는 커밋", git_ok("merge-base", "--is-ancestor", commit, "origin/main"),
         m["git"]["short"], f"{m['git']['short']}이 origin/main에 없음 (머지 안 된 브랜치로 빌드?)")


def check_model(c, m, sess, bucket):
    if m["model_version"] != "v1":
        c.add("model", SKIP, f"model_version={m['model_version']} (모델 파일 없음)")
        return
    repo_sums_text = git("show", f"{m['git']['commit']}:{MODEL_SUMS}")
    repo = parse_sums(repo_sums_text)
    c.ok("model: manifest = 커밋의 model-v1.sha256",
         repo.get("model.safetensors") == m["model"]["model_safetensors_sha256"],
         m["model"]["sha256_short"], "모델 sha256이 커밋의 api/model-v1.sha256과 다름")
    s3_text = sess.client("s3").get_object(Bucket=bucket, Key=MODEL_PREFIX + "SHA256SUMS")["Body"].read().decode()
    c.ok("model: 커밋의 model-v1.sha256 = S3 SHA256SUMS", parse_sums(s3_text) == repo,
         f"{len(repo)}개 파일 일치", "S3 models/pii-ner/v1/SHA256SUMS와 다름 (모델이 바뀜?)")


def check_image(c, m, sess):
    ecr = sess.client("ecr")
    img = m["image"]
    try:
        by_digest = ecr.describe_images(repositoryName=ECR_REPO, imageIds=[{"imageDigest": img["digest"]}])
    except ecr.exceptions.ImageNotFoundException:
        c.add("image: ECR에 digest 있음", FAIL, f"{img['digest'][:19]}… 없음")
        return
    d = by_digest["imageDetails"][0]
    c.add("image: ECR에 digest 있음", PASS, f"{img['digest'][:19]}…")
    c.ok("image: 태그가 같은 digest", img["tag"] in d.get("imageTags", []),
         img["tag"], f"태그 {img['tag']}가 다른 이미지로 옮겨짐 (태그 덮어쓰기?)")
    sr = scan_result(ecr, {"imageDigest": img["digest"]})
    scan, counts = sr["status"], sr["severity_counts"]
    if scan != "COMPLETE":
        c.add("scan: 취약점 스캔", FAIL, f"스캔 상태 {scan}")
    elif counts.get("CRITICAL", 0):
        c.add("scan: CRITICAL 0", FAIL, f"CRITICAL {counts['CRITICAL']}")
    else:
        c.add("scan: CRITICAL 0", WARN if counts.get("HIGH") else PASS, json.dumps(counts, sort_keys=True))


def check_task_def(c, m, sess):
    td_m = m.get("task_definition")
    if not td_m:
        c.add("taskdef", SKIP, "manifest에 Task Definition 없음 (등록 뒤 --task-def로 다시 만들기)")
        return
    td = sess.client("ecs").describe_task_definition(
        taskDefinition=f"{td_m['family']}:{td_m['revision']}")["taskDefinition"]
    ct = td["containerDefinitions"][0]
    env = {e["name"]: e["value"] for e in ct.get("environment", [])}
    secrets = {s["name"]: s["valueFrom"] for s in ct.get("secrets", [])}
    c.ok("taskdef: 이미지 digest 고정", ct["image"].endswith(f"{ECR_REPO}@{m['image']['digest']}"),
         "garim@sha256:…", "이미지가 digest가 아니거나 manifest digest와 다름 (태그는 덮어쓸 수 있음)")
    c.ok("taskdef: MODEL_VERSION", env.get("MODEL_VERSION", "v1") == m["model_version"],
         m["model_version"], f"{env.get('MODEL_VERSION')} ≠ {m['model_version']}")
    c.ok("taskdef: 1 vCPU · 2GB", (td.get("cpu"), td.get("memory")) == ("1024", "2048"),
         "1024 · 2048", f"{td.get('cpu')} · {td.get('memory')} (바꿨으면 비용표·OMP_NUM_THREADS 확인)")
    c.ok("taskdef: API_KEY는 SSM", secrets.get("API_KEY", "").endswith(f":parameter{API_KEY_PARAM}"),
         API_KEY_PARAM, "secrets에 API_KEY(SSM /garim/api-key)가 없음 → ECS에서 서버가 안 뜸")
    c.ok("taskdef: API_KEY를 환경 변수로 넣지 않음", "API_KEY" not in env, "", "키 값이 Task Definition에 평문으로 들어감")
    c.ok("taskdef: S3_BUCKET 있음", bool(env.get("S3_BUCKET")), "", "S3_BUCKET 없음 → ECS에서 서버가 안 뜸")
    c.ok("taskdef: initProcessEnabled", ct.get("linuxParameters", {}).get("initProcessEnabled", False),
         "", "꺼져 있음 → 종료 신호를 놓침 (api/README)")
    hc = ct.get("healthCheck")
    c.ok("taskdef: 헬스 체크 · startPeriod ≥ 60", bool(hc) and hc.get("startPeriod", 0) >= 60,
         f"startPeriod {hc.get('startPeriod') if hc else '-'}", "헬스 체크 없음 또는 startPeriod < 60")
    roles = (td.get("executionRoleArn", "").endswith(f"/{EXEC_ROLE}"), td.get("taskRoleArn", "").endswith(f"/{TASK_ROLE}"))
    c.ok("taskdef: 역할", all(roles), f"{EXEC_ROLE} · {TASK_ROLE}", "실행 역할·작업 역할 이름이 다름")
    # (N+1) × 최악 추론 8초 + 최악 저장 18초 ≤ ALB 유휴 60초 → 1~4 (#30, #32 6번). 없으면 코드 기본값 6이라 FAIL
    q = env.get("MAX_QUEUE", "")
    c.ok("taskdef: MAX_QUEUE 1~4", q.isdigit() and 1 <= int(q) and (int(q) + 1) * 8 + 18 <= 60,
         q, f"{q or '없음(코드 기본값 6)'} → 끝 요청이 503이 아니라 ALB 504로 끊김 (#32: 1~4)")


def check_health(c, m, url):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=5) as r:
            h = json.loads(r.read())
    except Exception as e:  # noqa: BLE001 — 어떤 실패든 FAIL로 남긴다
        c.add("health: /health 응답", FAIL, type(e).__name__)
        return
    c.ok("health: model_loaded", h.get("model_loaded") is True, "", f"status={h.get('status')}")
    c.ok("health: model_version", h.get("model_version") == m["model_version"],
         h.get("model_version"), f"{h.get('model_version')} ≠ {m['model_version']}")
    want = m["model"]["sha256_short"] if m.get("model") else None
    c.ok("health: model_sha256", h.get("model_sha256") == want, str(want), f"{h.get('model_sha256')} ≠ {want}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("manifest")
    ap.add_argument("--health-url", help="배포 뒤: ALB 주소 (http://…)")
    ap.add_argument("--write", action="store_true", help="결과를 manifest에 기록")
    a = ap.parse_args()

    path = (ROOT / a.manifest) if not a.manifest.startswith("/") else __import__("pathlib").Path(a.manifest)
    m = json.loads(path.read_text(encoding="utf-8"))
    env = load_env()
    sess = session()
    c = Checks()
    check_git(c, m)
    check_model(c, m, sess, env["S3_BUCKET"])
    check_image(c, m, sess)
    check_task_def(c, m, sess)
    if a.health_url:
        check_health(c, m, a.health_url)
    else:
        c.add("health", SKIP, "배포 뒤 --health-url로 확인")

    width = max(len(r["check"]) for r in c.rows)
    for r in c.rows:
        print(f"{r['status']:4}  {r['check']:<{width}}  {r['detail']}")
    verdict = FAIL if c.failed else PASS
    print(f"\n결과: {verdict} ({m['release']})")
    if a.write:
        m["verification"] = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "result": verdict, "checks": c.rows}
        path.write_text(dump(m), encoding="utf-8")
    sys.exit(1 if c.failed else 0)


if __name__ == "__main__":
    main()
