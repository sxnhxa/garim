"""GARIM 마스킹 API (명세 docs/api-spec.md v0.2.1).

원문 보호: 입력 원문은 어떤 응답·로그에도 넣지 않는다. 오류 응답도 받은 값을 돌려주지 않는다.
"""
import hmac
import json
import logging
import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from http import HTTPMethod, HTTPStatus
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.address_detect import detect_address
from app.regex_detect import detect

API_DIR = Path(__file__).resolve().parent.parent
# v0 = 정규식만, baseline = 공개 NER의 인물(PS) + v0 정규식(주소 포함), v1 = 자체 학습 NER + 정규식
MODEL_VERSION = os.getenv("MODEL_VERSION") or "v0"
if MODEL_VERSION not in ("v0", "baseline", "v1"):
    raise SystemExit(f"MODEL_VERSION은 v0·baseline·v1 중 하나여야 합니다: {MODEL_VERSION!r}")
MODEL_DIR = Path(os.getenv("MODEL_DIR") or API_DIR / "models" / "pii-ner" / "v1")
# 레포에 고정한 v1 모델 파일 sha256(S3 models/pii-ner/v1/SHA256SUMS와 같은 바이트). 적재 전에 이것과 대조한다
MODEL_SUMS = API_DIR / "model-v1.sha256"
# 기준선: 3버전 비교(v0·기준선·v1) 채점 전용, 배포하지 않는다. Hugging Face 공개 모델을 커밋으로 고정해 받고
# model-baseline.sha256과 대조한다. 라이선스 표기가 없어서 가중치를 레포·S3·이미지에 넣지 않는다
BASELINE_REPO = "Leo97/KoELECTRA-small-v3-modu-ner"
BASELINE_REV = "bb9d562674e260712d9779f140ff5564a9e44d36"
BASELINE_SUMS = API_DIR / "model-baseline.sha256"
# 이 모델은 한 번에 넣는 길이가 길수록 이름을 놓친다. 가짜 글 4종에서 이름을 덮은 비율이 v1과 같은 160토큰 창은
# 0.48~0.57, 8토큰 창(3토큰 겹침)은 0.93~0.96이었다. 고른 과정과 시도한 설정 전부는 api/README.md "기준선"
BASELINE_WINDOW, BASELINE_STRIDE = 8, 3
ner = None  # v1·기준선: 백그라운드 적재가 끝나면 app.ner.NerModel
MAX_CHARS = int(os.getenv("MAX_CHARS", "5000"))
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", "102400"))
# 비어 있으면 로컬 모드(명세 0절): 저장·중복 검사를 건너뛰고 /results는 항상 404
S3_BUCKET = os.getenv("S3_BUCKET") or ""
DDB_TABLE = os.getenv("DDB_TABLE") or "garim-requests"
# 비어 있으면 키 검사를 하지 않는다(로컬·pytest). 배포에서는 SSM → Task Definition secrets로 넣는다
API_KEY = os.getenv("API_KEY") or ""
if not API_KEY.isascii():  # 헤더는 latin-1로 풀려서 ASCII 밖 키는 맞는 값을 보내도 항상 401이 된다
    raise SystemExit("API_KEY는 ASCII 문자만 쓸 수 있습니다.")
# 처리 중 1건 + 대기 MAX_QUEUE건을 넘으면 바로 503 SERVER_BUSY. 6은 #32의 잠정값이고, 저장 시간까지 넣은 식(아래 _aws)과
# Fargate 실측으로 확정한다(docs/cloud-ops-plan.md 2절)
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "6"))
# ECS(Fargate 1.4+)는 모든 컨테이너에 이 변수를 넣는다. 거기서 설정 하나를 빠뜨리면 저장이나 인증이 소리 없이
# 꺼진 채 정상 응답하게 된다 → 아예 안 뜨게 해서 배포가 실패로 드러나게 한다
if os.getenv("ECS_CONTAINER_METADATA_URI_V4") and not (S3_BUCKET and API_KEY):
    raise SystemExit("ECS에서는 S3_BUCKET과 API_KEY가 둘 다 있어야 합니다.")
s3 = ddb = None
if S3_BUCKET:
    # 클라이언트는 스레드 안전하다(resource는 아님). 저장은 대기 슬롯을 잡은 채 돌아서 그 시간도 ALB 유휴 제한 60초
    # 안에 들어가야 한다: (MAX_QUEUE+1) × 최악 추론 + 최악 저장(호출 3번 × 시도 2번 × (연결 1초 + 읽기 2초)) ≤ 60초
    _aws = {"region_name": os.getenv("AWS_REGION") or "ap-northeast-2",
            "config": Config(connect_timeout=1, read_timeout=2, retries={"mode": "standard", "max_attempts": 2})}
    s3, ddb = boto3.client("s3", **_aws), boto3.client("dynamodb", **_aws)
INVALID_REQUEST_MESSAGE = "요청 형식이 올바르지 않습니다."
LABELS = {
    "NAME": "[이름]", "ADDRESS": "[주소]", "RRN": "[주민등록번호]",
    "PHONE": "[전화번호]", "EMAIL": "[이메일]", "ACCOUNT": "[계좌번호]",
}

def baseline_dir() -> Path:
    """기준선 모델을 HF 기본 캐시에 받고(있으면 그대로) 그 폴더를 돌려준다. 첫 실행만 인터넷이 필요하다.
    받는 파일은 sha256 목록의 6개뿐이다(피클 .bin 제외). allow_patterns를 빼면 캐시가 있어도 오프라인에서 실패하고,
    local_dir로 받으면 그 폴더에 .cache가 생겨 verify가 막는다."""
    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import disable_progress_bars

    disable_progress_bars()  # 진행바가 JSON 아닌 줄로 로그에 섞인다
    files = [line.split("  ", 1)[1] for line in BASELINE_SUMS.read_text(encoding="utf-8").splitlines()]
    return Path(snapshot_download(BASELINE_REPO, revision=BASELINE_REV, allow_patterns=files))


def load_ner() -> None:
    """v1·기준선 모델 적재(백그라운드 스레드). 실패하면 프로세스를 끝낸다: 모델 없는 서버가 503만 내며 떠 있는 것보다
    ECS가 작업을 다시 띄우고 로그에 이유가 남는 게 낫다. 이 로그에는 입력이 섞일 일이 없다(요청 전에 도는 일)."""
    global ner
    start = time.perf_counter()
    try:
        from app.ner import NerModel
        if MODEL_VERSION == "v1":
            loaded = NerModel(MODEL_DIR, MODEL_SUMS)
        else:
            loaded = NerModel(baseline_dir(), BASELINE_SUMS, BASELINE_WINDOW, BASELINE_STRIDE)
        loaded.predict("준비 확인")  # 첫 추론이 느리다(0.4초). 실제 첫 요청 대신 여기서 치른다
    except BaseException as exc:
        print(json.dumps({"timestamp": utc_now(), "event": "MODEL_LOAD_FAILED", "model_version": MODEL_VERSION,
                          "exception": type(exc).__name__, "message": str(exc)[:300]}, ensure_ascii=False), flush=True)
        os._exit(1)
    ner = loaded
    print(json.dumps({"timestamp": utc_now(), "event": "MODEL_LOADED", "model_version": MODEL_VERSION,
                      "model_sha256": ner.sha256[:12], "load_ms": round((time.perf_counter() - start) * 1000)}), flush=True)


@asynccontextmanager
async def lifespan(app):
    # 명세 4절: 서버를 먼저 띄우고 모델은 백그라운드로 적재한다. 그동안 /health는 503 loading, /mask는 503 MODEL_NOT_READY
    if MODEL_VERSION != "v0":
        threading.Thread(target=load_ner, name="load-ner", daemon=True).start()
    yield


# 끝 슬래시 자동 이동(/mask/ → 307 → /mask)을 끈다. 켜 두면 요청 1번이 로그 2줄(성공 건수 2배)이 되고,
# 307 Location 헤더가 쿼리를 그대로 되돌린다. 주소를 틀리면 404로 바로 드러나게 한다
app = FastAPI(title="GARIM", redirect_slashes=False, lifespan=lifespan)
# uvicorn 접속 로그는 주소를 쿼리까지 그대로 찍는다("GET /mask?text=..."). 실행 옵션을 빠뜨려도 꺼지게 코드에서 끈다
# (`uvicorn app.main:app`으로 띄울 때 기준. 파이썬 안에서 이 모듈을 import한 뒤 uvicorn.run()을 부르면 다시 켜진다)
# 대신 요청마다 아래 log_request가 원문 없는 JSON 한 줄을 남긴다(명세 6절)
logging.getLogger("uvicorn.access").disabled = True
# python-multipart는 깨진 업로드를 받으면 JSON이 아닌 경고 줄을 찍고, 거기에 입력 바이트 값이 따라 나온다
logging.getLogger("python_multipart").setLevel(logging.ERROR)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


def is_uuid4(value) -> bool:
    # 소문자·하이픈 표준 형태만 받는다. 대문자 등을 받아 고쳐 쓰면 보낸 id와 응답 id가 달라진다
    if not isinstance(value, str):
        return False
    try:
        u = uuid.UUID(value)
    except ValueError:
        return False
    return u.version == 4 and str(u) == value


def error_response(request: Request, status: int, code: str, message: str) -> JSONResponse:
    if not getattr(request.state, "request_id", None):
        request.state.request_id = str(uuid.uuid4())
    request.state.error_code = code
    return JSONResponse(
        status_code=status,
        content={"request_id": request.state.request_id, "status": "FAILED", "error": {"code": code, "message": message}},
    )


def set_request_id(request: Request, value) -> None:
    # 받은 값이 UUID v4가 아니면 받은 값을 돌려주지 않고 서버가 새로 만든 id를 쓴다(명세 0절)
    if value is None:
        request.state.request_id = str(uuid.uuid4())
    elif is_uuid4(value):
        request.state.request_id = value
    else:
        request.state.request_id = str(uuid.uuid4())
        raise ApiError(422, "INVALID_REQUEST_ID", "request_id는 UUID v4 형식이어야 합니다.")


QUEUED_PATHS = ("/mask", "/mask/file")
inflight = 0  # 이벤트 루프 스레드 하나에서만 바뀌어서 잠금이 필요 없다


# log_request보다 먼저 등록해야 안쪽에서 돈다(나중에 등록한 미들웨어가 바깥) → 여기서 거절한 것도 요청 로그에 남는다.
# 둘 다 본문을 읽기 전에 거절한다. 그래서 응답 request_id는 보낸 값이 아니라 서버가 새로 만든 값이다
@app.middleware("http")
async def gate(request: Request, call_next):
    global inflight
    path = request.url.path
    # 헤더는 latin-1로 풀려 들어와 아무 글자나 올 수 있다. compare_digest는 ASCII 밖 str에서 예외가 나서 바이트로 비교한다
    if API_KEY and path != "/health" and not hmac.compare_digest(
            request.headers.get("x-api-key", "").encode(), API_KEY.encode()):
        return error_response(request, 401, "INVALID_API_KEY", "API 키가 없거나 올바르지 않습니다.")
    if path not in QUEUED_PATHS:
        return await call_next(request)
    # 추론은 전용 스레드 하나에서 한 번에 하나씩이라 몰리면 대기 줄이 끝없이 길어진다(ALB가 60초에 끊어 504).
    # 그 전에 거절해서 클라이언트가 다른 태스크로 다시 보내게 한다
    if inflight > MAX_QUEUE:
        resp = error_response(request, 503, "SERVER_BUSY", "요청이 많아 지금은 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.")
        resp.headers["Retry-After"] = "2"
        return resp
    inflight += 1
    try:
        return await call_next(request)
    finally:
        inflight -= 1


@app.middleware("http")
async def log_request(request: Request, call_next):
    start = time.perf_counter()
    exception = None
    try:
        resp = await call_next(request)
    except Exception as exc:
        # Starlette 기본 500 처리는 응답을 보낸 뒤 예외를 다시 던져서, uvicorn이 예외 메시지(입력이 섞일 수 있음)를
        # 로그에 찍는다. 여기서 삼키고 로그에는 예외 클래스 이름만 남긴다(명세 6절)
        exception = type(exc).__name__
        resp = error_response(request, 500, "INTERNAL_ERROR", "처리 중 오류가 발생했습니다.")
    # API 요청과 모든 오류에는 request_id가 붙는다. 없는 건 헬스 체크 성공(ECS가 30초마다 부름)과
    # /docs·/openapi.json뿐이라 남기지 않는다. 남기면 로그와 성공 건수 지표가 이걸로 덮인다
    if not getattr(request.state, "request_id", None):
        return resp
    # 주소는 실제 경로가 아니라 라우트 모양("POST /mask")으로 남긴다. 실제 경로·메서드 자리에는 아무 글자나 들어올 수 있다
    route = request.scope.get("route")
    method = request.method if request.method in HTTPMethod.__members__ else "OTHER"
    state = request.state
    print(json.dumps({
        "timestamp": utc_now(),
        "request_id": getattr(state, "request_id", None),
        "endpoint": f"{method} {route.path}" if route else None,
        "http_status": resp.status_code,
        "status": "SUCCESS" if resp.status_code < 400 else "FAILED",
        "error_code": getattr(state, "error_code", None),
        "model_version": MODEL_VERSION,
        "latency_ms": getattr(state, "latency_ms", round((time.perf_counter() - start) * 1000)),
        "char_count": getattr(state, "char_count", None),
        "entity_counts": getattr(state, "entity_counts", None),
        "exception": exception,
    }), flush=True)
    return resp


@app.exception_handler(ApiError)
async def on_api_error(request: Request, exc: ApiError):
    return error_response(request, exc.status, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def on_validation_error(request: Request, exc: RequestValidationError):
    # FastAPI 기본 422는 받은 값(input)을 그대로 돌려준다 → 오류 종류만 남긴다
    # body는 JSON이면 dict, /mask/file(multipart)이면 FormData. 둘 다 Mapping이라 request_id만 꺼내 본다
    body = exc.body if isinstance(exc.body, Mapping) else {}
    try:
        set_request_id(request, body.get("request_id"))
    except ApiError as e:
        return error_response(request, e.status, e.code, e.message)
    return error_response(request, 422, "INVALID_REQUEST", INVALID_REQUEST_MESSAGE)


@app.exception_handler(StarletteHTTPException)
async def on_http_error(request: Request, exc: StarletteHTTPException):
    # FastAPI가 본문을 못 읽으면(UTF-8 아님 등) 400을 낸다 → 명세의 "그 밖의 형식 오류"
    if exc.status_code == 400:
        return error_response(request, 422, "INVALID_REQUEST", INVALID_REQUEST_MESSAGE)
    # 404·405는 명세 코드표에 없어서 HTTP 상태 이름(NOT_FOUND 등)을 코드로 쓴다
    resp = error_response(request, exc.status_code, HTTPStatus(exc.status_code).name, "지원하지 않는 주소나 메서드입니다.")
    resp.headers.update(exc.headers or {})
    return resp


# async: 스레드풀에 줄을 서지 않는다. /mask가 스레드풀 40자리를 다 차지하고 모델 순서를 기다려도 헬스 체크는 바로 답한다
@app.get("/health")
async def health():
    # v0은 모델이 없어서 항상 적재 완료로 본다(명세 4절)
    if MODEL_VERSION == "v0":
        return {"status": "ok", "model_loaded": True, "model_version": MODEL_VERSION, "model_sha256": None}
    if ner is None:
        return JSONResponse(status_code=503, content={
            "status": "loading", "model_loaded": False, "model_version": MODEL_VERSION, "model_sha256": None})
    # 가중치(model.safetensors) sha256 앞 12자리. S3 SHA256SUMS의 그 줄과 바로 맞춰 볼 수 있다
    return {"status": "ok", "model_loaded": True, "model_version": MODEL_VERSION, "model_sha256": ner.sha256[:12]}


def merge_same_type(text: str, entities: list[dict]) -> list[dict]:
    # 명세 마스킹 규칙 2: 같은 종류가 겹치거나 맞닿거나 사이에 공백만 있으면 하나로 합친다([전화번호] [전화번호] 방지)
    merged = []
    for e in sorted(entities, key=lambda e: e["start"]):
        last = merged[-1] if merged else None
        if last and last["type"] == e["type"] and not text[last["end"]:e["start"]].strip():
            last["end"] = max(last["end"], e["end"])
            if e["source"] == "regex":
                last["source"] = "regex"
        else:
            merged.append(dict(e))
    return merged


def cut_regex_overlaps(text: str, ner_spans: list[dict], regex_spans: list[dict]) -> list[dict]:
    """명세 마스킹 규칙 1: NER 구간에서 정규식과 겹친 부분만 잘라내고 나머지는 NER type으로 남긴다.
    잘린 조각 양끝의 공백은 떼고, 글자·숫자가 하나도 없는 조각(" (" 같은)은 버린다. 가릴 내용이 없어서다."""
    out = []
    for n in ner_spans:
        pieces = [(n["start"], n["end"])]
        for r in regex_spans:
            pieces = [p for s, e in pieces for p in ((s, min(e, r["start"])), (max(s, r["end"]), e)) if p[0] < p[1]]
        for s, e in pieces:
            piece = text[s:e]
            if any(c.isalnum() for c in piece):
                s += len(piece) - len(piece.lstrip())
                e -= len(piece) - len(piece.rstrip())
                out.append({"type": n["type"], "start": s, "end": e, "source": "ner"})
    return out


def apply_masks(text: str, entities: list[dict]) -> str:
    parts, pos = [], 0
    for e in entities:
        parts += [text[pos:e["start"]], LABELS[e["type"]]]
        # 구간이 겹쳐 들어와도(지금은 detect가 합쳐서 없음, NER을 붙이면 생길 수 있음) 이미 가린 글자를 다시 내보내지 않는다
        pos = max(pos, e["end"])
    return "".join(parts) + text[pos:]


def mask_text(request: Request, text: str) -> dict:
    # /mask와 /mask/file이 같이 쓴다. latency_ms는 여기(검증)부터 마스킹 끝까지(명세 1절)
    start = time.perf_counter()
    if MODEL_VERSION != "v0" and ner is None:
        raise ApiError(503, "MODEL_NOT_READY", "모델을 불러오는 중입니다. 잠시 후 다시 시도해 주세요.")
    try:
        # 짝 없는 서로게이트(JS에서 이모지를 반만 자른 경우)는 응답을 만들 때 500이 난다 → 형식 오류로 막는다
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(422, "INVALID_REQUEST", INVALID_REQUEST_MESSAGE)
    request.state.char_count = len(text)
    if not text.strip():
        raise ApiError(422, "EMPTY_TEXT", "텍스트가 비어 있습니다.")
    if len(text) > MAX_CHARS:
        raise ApiError(422, "TEXT_TOO_LONG", f"텍스트는 {MAX_CHARS:,}자 이하여야 합니다.")
    found = detect(text)
    if MODEL_VERSION == "v1":  # 명세 0절: 이름·주소는 NER. 정규식과 겹친 부분은 정규식이 가져간다
        found += cut_regex_overlaps(text, ner.predict(text), found)
    else:  # v0·기준선: 주소는 도로명 정규식
        found += detect_address(text, found)
        if MODEL_VERSION == "baseline":
            # 공개 모델 15개 태그 중 PS(인물)만 이름으로 쓴다. 주소 정규식과 겹친 부분도 정규식이 가져간다(규칙 1).
            # 이름을 앞세우면 도로명 속 인명("세종대로"의 세종)에 주소 후보가 통째로 버려져 주소가 노출된다
            names = [dict(s, type="NAME") for s in ner.predict(text) if s["type"] == "PS"]
            found += cut_regex_overlaps(text, names, found)
    entities = merge_same_type(text, found)
    masked = apply_masks(text, entities)
    request.state.entity_counts = dict(Counter(e["type"] for e in entities))
    request.state.latency_ms = round((time.perf_counter() - start) * 1000)
    result = {
        "request_id": request.state.request_id,
        "status": "SUCCESS",
        "model_version": MODEL_VERSION,
        "masked_text": masked,
        "entities": entities,
        "entity_counts": request.state.entity_counts,
        "char_count": len(text),
        "latency_ms": request.state.latency_ms,
        "created_at": utc_now(),
    }
    if S3_BUCKET:
        store(result)
    return result


def store(result: dict) -> None:
    """성공한 요청만 기록한다(명세 3절). 원문은 어디에도 넣지 않는다.
    ① DynamoDB에 PENDING으로 request_id를 차지 → ② S3에 마스킹본 → ③ 같은 기록을 SUCCESS로 덮어쓴다.
    - 이미 SUCCESS인 id만 409다. 그래서 S3가 실패해 PENDING으로 남은 id는 같은 id로 다시 보내면 처리되고,
      ①이 실제로는 성공했는데 응답만 늦어 SDK가 다시 보낸 경우도 자기 PENDING에 걸리지 않는다.
    - S3보다 먼저 쓰는 이유: 순서를 바꾸면 이미 처리된 id로 다시 온 요청이 409를 받기 전에 원래 마스킹본을 덮어쓴다.
    - 셋 다 PutItem이라 작업 역할 권한(PutItem·GetItem)을 늘리지 않는다."""
    rid = result["request_id"]
    key = f"masked/{result['created_at'][:10]}/{rid}.txt"  # 날짜는 UTC(created_at과 같은 기준)
    item = {
        "request_id": {"S": rid},
        "status": {"S": result["status"]},
        "char_count": {"N": str(result["char_count"])},
        "entity_counts": {"M": {k: {"N": str(v)} for k, v in result["entity_counts"].items()}},
        "model_version": {"S": result["model_version"]},
        "latency_ms": {"N": str(result["latency_ms"])},
        "created_at": {"S": result["created_at"]},
        "s3_key": {"S": key},
    }
    try:
        ddb.put_item(TableName=DDB_TABLE, Item={**item, "status": {"S": "PENDING"}},
                     ConditionExpression="attribute_not_exists(request_id) OR #s = :pending",
                     ExpressionAttributeNames={"#s": "status"},  # status는 DynamoDB 예약어
                     ExpressionAttributeValues={":pending": {"S": "PENDING"}})
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        raise ApiError(409, "DUPLICATE_REQUEST_ID", "이미 처리된 request_id입니다.")
    s3.put_object(Bucket=S3_BUCKET, Key=key, Body=result["masked_text"].encode("utf-8"),
                  ContentType="text/plain; charset=utf-8")
    # ponytail: 같은 id가 동시에 두 번 오면 둘 다 PENDING을 지나 나중 것이 이긴다. 클라이언트가 id를 재사용하는 버그라 막지 않는다
    ddb.put_item(TableName=DDB_TABLE, Item=item)


class MaskRequest(BaseModel):
    text: str
    request_id: str | None = None


@app.post("/mask")
def mask(req: MaskRequest, request: Request):
    set_request_id(request, req.request_id)
    return mask_text(request, req.text)


@app.post("/mask/file")
async def mask_file(request: Request, file: UploadFile, request_id: str | None = Form(None)):
    set_request_id(request, request_id)
    # 파일 이름은 응답·로그에 넣지 않는다(이름에도 개인정보가 들어갈 수 있다)
    if not (file.filename or "").lower().endswith(".txt"):
        raise ApiError(422, "INVALID_FILE_TYPE", ".txt 파일만 받습니다.")
    data = await file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ApiError(422, "FILE_TOO_LARGE", f"파일은 {MAX_FILE_BYTES // 1024}KB 이하여야 합니다.")
    try:
        # 메모장이 맨 앞에 붙이는 BOM은 떼고 읽는다. 위치는 이렇게 읽은 텍스트 기준(명세 2절)
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError(422, "INVALID_ENCODING", "UTF-8 텍스트 파일만 받습니다.")
    # async 함수 안에서 바로 부르면 v1 추론(수 초) 동안 이벤트 루프가 멈춰 헬스 체크까지 모든 요청이 선다
    return await run_in_threadpool(mask_text, request, text)


@app.get("/results/{request_id}")
def results(request_id: str, request: Request):
    set_request_id(request, request_id)
    item = None
    if S3_BUCKET:  # 로컬 모드는 기록이 없어서 항상 404(명세 0절)
        # 방금 쓴 기록도 바로 보이게 강한 일관성으로 읽는다
        item = ddb.get_item(TableName=DDB_TABLE, Key={"request_id": {"S": request_id}}, ConsistentRead=True).get("Item")
    # 저장 중이거나 S3에서 실패해 PENDING으로 남은 기록은 성공 기록이 아니라서 없는 것으로 본다
    if not item or item["status"]["S"] != "SUCCESS":
        raise ApiError(404, "RESULT_NOT_FOUND", "처리 기록이 없습니다.")
    try:
        masked = s3.get_object(Bucket=S3_BUCKET, Key=item["s3_key"]["S"])["Body"].read().decode("utf-8")
    except ClientError as exc:
        # 30일 수명 주기로 지워졌으면 null(명세 3절). masked/ 목록 권한이 있어야 403 대신 NoSuchKey가 온다(infra/README)
        if exc.response["Error"]["Code"] != "NoSuchKey":
            raise
        masked = None
    return {
        "request_id": request_id,
        "status": item["status"]["S"],
        "model_version": item["model_version"]["S"],
        "masked_text": masked,
        "entity_counts": {k: int(v["N"]) for k, v in item["entity_counts"]["M"].items()},
        "char_count": int(item["char_count"]["N"]),
        "latency_ms": int(item["latency_ms"]["N"]),
        "created_at": item["created_at"]["S"],
    }
