# GARIM API v1 이미지 (CPU 전용). 빌드 전에 모델을 models/pii-ner/v1/에 받아 둔다 → api/README.md "Docker"
#   docker build --platform linux/amd64 -t garim:v1 api
FROM python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
# ↑ python:3.12-slim-bookworm (3.12.16). 태그는 다시 밀려 올라가서 digest로 고정한다

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # 모델은 이미지 안 파일만 쓴다. 허깅페이스 허브에 접속하지 않는다
    HF_HUB_OFFLINE=1 \
    HF_HOME=/tmp/hf \
    # Fargate 1 vCPU 기준. 스레드를 코어 수만큼 띄우면 CPU 할당량 안에서 서로 다퉈 더 느려진다
    OMP_NUM_THREADS=1 \
    MODEL_VERSION=v1 \
    MODEL_DIR=/app/models/pii-ner/v1
WORKDIR /app

# 제일 크고 잘 안 바뀌는 것부터(빌드 캐시)
RUN pip install --index-url https://download.pytorch.org/whl/cpu torch==2.11.0+cpu
COPY requirements.txt requirements-ner.txt constraints-ner.txt ./
RUN pip install -r requirements-ner.txt -c constraints-ner.txt

COPY model-v1.sha256 ./
COPY models/pii-ner/v1/ models/pii-ner/v1/
COPY app/ app/
# 레포에 고정한 sha256과 다르거나, 빠지거나, 목록에 없는 파일이 끼면 빌드가 멈춘다(앱이 적재 때 하는 것과 같은 검사)
RUN python -c "from pathlib import Path; from app.ner import verify; verify(Path('models/pii-ner/v1'), Path('model-v1.sha256'))"
RUN useradd --system --uid 10001 --create-home garim
USER garim
EXPOSE 8000
# `uvicorn app.main:app` CLI로 띄운다. 파이썬에서 uvicorn.run(app)을 부르면 접속 로그(쿼리 포함)가 다시 켜진다
# keep-alive는 ALB 유휴 제한(기본 60초) + 5초. uvicorn 기본 5초면 uvicorn이 먼저 닫은 연결로 ALB가 요청을 보내 502가 난다
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-keep-alive", "65"]
