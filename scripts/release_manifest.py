"""배포 버전 기록(release manifest) 만들기 (#18).

배포할 이미지 하나에 대해 "무엇을 배포하는지"를 한 파일에 남긴다.
  Git 커밋 · model_version · 모델 sha256 · 학습 데이터 버전·sha256 · ECR 태그·digest·스캔 결과 · Task Definition 리비전·설정

사용:
  AWS_PROFILE=garim python scripts/release_manifest.py --tag v1-<커밋 앞 7자리> [--task-def garim:3]
  → releases/<태그>.json. 그다음 scripts/verify_release.py로 검증해서 PASS인 것만 배포한다.

계정 ID가 들어가는 값(ARN, ECR 레지스트리 주소)은 넣지 않는다(public 레포).
"""
import argparse
import json
import re
import sys
from datetime import datetime, timezone

from release_lib import (ECR_REPO, scan_result, MODEL_PREFIX, MODEL_SUMS, ROOT, dump, git, git_ok, load_env, parse_sums,
                         session, sha256_text, strip_arn, strip_registry)


def git_info(commit: str) -> dict:
    full = git("rev-parse", commit)
    git("fetch", "-q", "origin", "main")
    return {
        "commit": full,
        "short": full[:7],
        "on_origin_main": git_ok("merge-base", "--is-ancestor", full, "origin/main"),
        # 이미지를 이 커밋으로 빌드했는지는 사람이 확인한다. api/에 커밋 안 한 변경이 있으면 기록만 남긴다
        "api_dirty": bool(git("status", "--porcelain", "--", "api")) if full == git("rev-parse", "HEAD") else None,
    }


def model_info(commit: str, model_version: str, sess, bucket: str) -> dict | None:
    if model_version != "v1":
        return None  # v0은 모델이 없고, baseline은 비교 채점 전용(배포 안 함, #32)
    sums_text = git("show", f"{commit}:{MODEL_SUMS}")
    sums = parse_sums(sums_text)
    info = {
        "sha256_short": sums["model.safetensors"][:12],  # /health model_sha256과 같은 값
        "model_safetensors_sha256": sums["model.safetensors"],
        "sha256sums_sha256": sha256_text(sums_text if sums_text.endswith("\n") else sums_text + "\n"),
        "files": sorted(sums),
    }
    # 학습 데이터 버전은 모델과 같이 올라간 metrics.json에서 읽는다(garim-train #3)
    body = sess.client("s3").get_object(Bucket=bucket, Key=MODEL_PREFIX + "metrics.json")["Body"].read()
    data = json.loads(body)["data"]
    info["train_data"] = {"version": data["version"],
                          "sha256_short": {k: v[:12] for k, v in sorted(data["sha256"].items())}}
    return info


def image_info(sess, tag: str) -> dict:
    ecr = sess.client("ecr")
    try:
        img = ecr.describe_images(repositoryName=ECR_REPO, imageIds=[{"imageTag": tag}])["imageDetails"][0]
    except ecr.exceptions.ImageNotFoundException:
        sys.exit(f"ECR {ECR_REPO}:{tag} 이미지가 없습니다. push한 뒤 다시 실행하세요.")
    info = {
        "repository": ECR_REPO,
        "tag": tag,
        "digest": img["imageDigest"],
        "pushed_at": img["imagePushedAt"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "size_mb": round(img["imageSizeInBytes"] / 1024 / 1024, 1),
    }
    info["scan"] = scan_result(ecr, {"imageDigest": img["imageDigest"]})
    return info


def task_def_info(sess, family_rev: str) -> dict:
    td = sess.client("ecs").describe_task_definition(taskDefinition=family_rev)["taskDefinition"]
    c = td["containerDefinitions"][0]
    env = {e["name"]: e["value"] for e in c.get("environment", [])}
    return {
        "family": td["family"],
        "revision": td["revision"],
        "cpu": td.get("cpu"),
        "memory": td.get("memory"),
        "image": strip_registry(c["image"]),
        # 버킷 이름은 레포에 안 적는다(있는지만)
        "environment": {k: ("<set>" if k == "S3_BUCKET" else v) for k, v in sorted(env.items())},
        "secrets": {s["name"]: strip_arn(s["valueFrom"]) for s in c.get("secrets", [])},
        "init_process_enabled": c.get("linuxParameters", {}).get("initProcessEnabled", False),
        "health_check": bool(c.get("healthCheck")),
        "start_period": c.get("healthCheck", {}).get("startPeriod"),
        "stop_timeout": c.get("stopTimeout"),
        "execution_role": strip_arn(td.get("executionRoleArn")),
        "task_role": strip_arn(td.get("taskRoleArn")),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", required=True, help="ECR 이미지 태그 (예: v1-33e6153)")
    ap.add_argument("--commit", help="이미지를 빌드한 Git 커밋 (기본: 태그 v1-<커밋>의 커밋, 태그에 없으면 HEAD)")
    ap.add_argument("--model-version", default="v1", choices=["v0", "v1"])
    ap.add_argument("--task-def", help="Task Definition family:revision (등록한 뒤에)")
    ap.add_argument("--out", help="저장 경로 (기본 releases/<태그>.json)")
    a = ap.parse_args()
    # 켠 뒤 manifest는 빌드보다 나중에 만들어서 HEAD가 빌드 커밋이 아닐 수 있다(12/8: 33e6153 이미지에 19f3eac가 기록됨)
    m = re.fullmatch(r"v\d+-([0-9a-f]{7,40})", a.tag)
    a.commit = a.commit or (m.group(1) if m else "HEAD")

    env = load_env()
    sess = session()
    manifest = {
        "schema": 1,
        "release": a.tag,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_version": a.model_version,
        "git": git_info(a.commit),
        "model": model_info(a.commit, a.model_version, sess, env["S3_BUCKET"]),
        "image": image_info(sess, a.tag),
        "task_definition": task_def_info(sess, a.task_def) if a.task_def else None,
    }
    out = ROOT / (a.out or f"releases/{a.tag}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(dump(manifest), encoding="utf-8")
    print(f"저장: {out.relative_to(ROOT)}")
    print(f"다음: python scripts/verify_release.py {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
