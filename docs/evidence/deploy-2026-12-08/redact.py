"""증빙용 가리기: stdin → stdout. 계정 ID · IP · ALB 주소 · 버킷 이름 · 리소스 ID를 가린다.

    python redact.py < raw.txt > 가린.txt

sha256(64자리)와 request_id(UUID)는 남긴다. 결과는 눈으로 한 번 더 본다.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def env_get(name: str) -> str:
    env = ROOT / ".env"
    if not env.exists():
        return ""
    vals = [l.split("=", 1)[1].strip().strip("'\"") for l in env.read_text().splitlines()
            if re.match(rf"\s*{name}\s*=", l)]
    return vals[-1] if vals else ""


SUBS = [
    (r"[\w.-]+\.elb\.amazonaws\.com", "<ALB>"),
    (r"[\w.-]+\.dkr\.ecr\.[\w-]+\.amazonaws\.com", "<ECR>"),
    (r"(?<![\d.])\d{12}(?![\d.])", "<account>"),  # 소수점 숫자(13011.123456789012)는 건드리지 않음
    (r"\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b", "<ip>"),
    (r"\b(sg|subnet|vpc|vpce|eni|igw|rtb|acl)-[0-9a-f]{8,17}\b", r"\1-<id>"),
    (r"(?<![\w.])[0-9a-f]{32}(?![\w.])", "<task-id>"),  # ECS Task ID
    (r"(?<![\w.])[0-9a-f]{16}(?![\w.])", "<id>"),  # ALB · 대상 그룹 ARN 끝
    (r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>"),
]


def main():
    text = sys.stdin.read()
    bucket = env_get("S3_BUCKET")
    if bucket:
        text = text.replace(bucket, "<bucket>")
    for pat, rep in SUBS:
        text = re.sub(pat, rep, text)
    sys.stdout.write(text)


if __name__ == "__main__":
    main()
