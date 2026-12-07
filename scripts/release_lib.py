"""release_manifest.py · verify_release.py 공통 함수.

레포가 public이라 계정 ID가 들어가는 값(ARN, ECR 레지스트리 주소, SSM valueFrom 전체)은 manifest에 넣지 않는다.
"""
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGION = os.getenv("AWS_REGION") or "ap-northeast-2"
ECR_REPO = "garim"
MODEL_SUMS = "api/model-v1.sha256"
MODEL_PREFIX = "models/pii-ner/v1/"
API_KEY_PARAM = "/garim/api-key"
EXEC_ROLE = "garim-task-execution-role"
TASK_ROLE = "garim-task-role"


def load_env() -> dict:
    """루트 .env를 읽는다(버킷 이름처럼 레포에 안 적는 값). 이미 있는 환경 변수가 우선."""
    env = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if k in env or k.startswith(("S3_", "AWS_"))})
    return env


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def git_ok(*args: str) -> bool:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True).returncode == 0


def parse_sums(text: str) -> dict:
    """`<sha256>  <파일명>` 줄들 → {파일명: sha256}"""
    out = {}
    for line in text.splitlines():
        m = re.fullmatch(r"([0-9a-f]{64})\s+\*?(.+)", line.strip())
        if m:
            out[m.group(2)] = m.group(1)
    return out


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip_arn(value: str | None) -> str | None:
    """arn:aws:iam::123456789012:role/name → name, arn:aws:ssm:…:parameter/garim/api-key → /garim/api-key"""
    if not value:
        return value
    if value.startswith("arn:aws:ssm:"):
        return "/" + value.split(":parameter/", 1)[1]
    if value.startswith("arn:aws:"):
        return value.rsplit("/", 1)[-1] if "/" in value else value.rsplit(":", 1)[-1]
    return value


def strip_registry(image: str) -> str:
    """123456789012.dkr.ecr.ap-northeast-2.amazonaws.com/garim@sha256:… → garim@sha256:…"""
    return image.split("/", 1)[1] if ".amazonaws.com/" in image else image


def session():
    import boto3  # scripts/requirements.txt
    return boto3.Session(region_name=REGION)


def scan_result(ecr, image_id: dict) -> dict:
    """ECR 기본 스캔 결과. describe_images에는 결과가 안 붙는 경우가 있어서 describe_image_scan_findings로 본다."""
    try:
        r = ecr.describe_image_scan_findings(repositoryName=ECR_REPO, imageId=image_id, maxResults=1)
    except ecr.exceptions.ScanNotFoundException:
        return {"status": "NONE", "severity_counts": {}}
    counts = r.get("imageScanFindings", {}).get("findingSeverityCounts", {})
    return {"status": r["imageScanStatus"]["status"], "severity_counts": dict(sorted(counts.items()))}


def dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
