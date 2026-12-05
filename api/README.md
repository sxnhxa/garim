# api

FastAPI 마스킹 서버 (담당: 강선우)

- `app/main.py` — 엔드포인트, 입력 검증, 오류 형식, 요청 로그, 마스킹
- `app/regex_detect.py` — 정규식 탐지 (RRN·PHONE·EMAIL·ACCOUNT)
- `app/address_detect.py` — 주소 정규식 (ADDRESS). v0·기준선에서 쓴다(v1은 NER)
- `app/ner.py` — v1 NER(자체 학습 klue/roberta-small, NAME·ADDRESS). 학습은 garim-train. 기준선의 공개 NER도 같은 클래스로 돈다
- `model-v1.sha256` — v1 모델 파일 sha256 목록. S3 `models/pii-ner/v1/SHA256SUMS`와 같은 바이트
- `model-baseline.sha256` — 기준선 공개 모델 파일 6개의 sha256 목록(아래 "기준선")
- `Dockerfile`, `requirements-ner.txt` — v1 이미지(CPU 전용 PyTorch). `constraints-ner.txt` = 이미지에 깔리는 간접 의존성까지 전부 고정한 판
- `tests/` — 가짜 데이터로만 테스트
- `loadtest/` — locust 부하 테스트(Faker 가짜 문장만). 이미지에는 안 들어간다(아래 "부하 테스트")
- 422 오류 핸들러는 FastAPI 기본값을 쓰지 않고 **입력 원문을 응답·로그에서 제거**
- 모델 파일은 git에 올리지 않는다. docker build 전에 S3 `models/pii-ner/v1/`에서 받아 두면 이미지에 들어간다(아래 "Docker")

## 버전 고르기

환경변수 `MODEL_VERSION`: 비우거나 `v0` = 정규식만(기본), `baseline` = 공개 NER의 인물(PS) + v0 정규식(채점 전용, 아래 "기준선"), `v1` = NER + 정규식. 그 밖의 값이면 서버가 뜨지 않는다.
v1은 `MODEL_DIR`(기본 `api/models/pii-ner/v1`)의 모델을 읽는다.

## 로컬 실행

Python 3.11 이상(코드가 `http.HTTPMethod`를 쓰고, fastapi·starlette도 3.11 이상을 요구한다).

```bash
cd api
pip install -r requirements-dev.txt
pytest -q
uvicorn app.main:app --port 8000 --no-access-log
```

- 서버는 꼭 `uvicorn app.main:app` 명령으로 띄운다(Dockerfile을 만들 때 CMD도 이 형식으로). 파이썬 안에서 `from app.main import app` 뒤 `uvicorn.run(app)`을 부르면 uvicorn 접속 로그가 다시 켜지는데, 이 로그는 주소를 쿼리까지 그대로 찍는다.
- `S3_BUCKET`이 비어 있으면 로컬 모드(명세 0절)다. 저장·409 중복 검사를 건너뛰고 `/results`는 항상 404. `API_KEY`가 비어 있으면 키 검사도 하지 않는다. 테스트(`conftest.py`)는 둘 다 끈 채로 돈다.
- 저장을 켜서 띄울 때(`garim-api-dev` 키 = 작업 역할과 같은 권한): `S3_BUCKET=<버킷> AWS_PROFILE=garim-dev uvicorn app.main:app --port 8000 --no-access-log`. 성공한 요청마다 DynamoDB `garim-requests`에 한 줄, S3 `masked/<UTC 날짜>/<request_id>.txt`에 마스킹본이 남는다. 이 키에는 삭제 권한이 없어서 테스트 기록이 남으니 가짜 문장만 보낸다.

v1을 로컬에서 띄울 때(윈도우는 PyPI torch가 CPU 판이라 그대로 깔린다. 리눅스는 Dockerfile처럼 CPU 판 torch를 먼저 깐다):

```bash
cd api
pip install -r requirements-dev.txt -r requirements-ner.txt
# models/pii-ner/v1/ 에 모델 6개 파일을 받아 둔다(아래 "Docker" 1번)
MODEL_VERSION=v1 uvicorn app.main:app --port 8000 --no-access-log
```

- 모델이 `api/models/pii-ner/v1/`에 있으면 `pytest`가 실제 모델 테스트까지 돈다(없으면 그 테스트만 건너뜀).

## 기준선 (baseline) — 3버전 비교 채점 전용

v0(정규식만) · 기준선(공개 NER) · v1(자체 학습 NER)을 같은 평가셋으로 채점해서 "직접 학습한 v1이 공개 모델보다 나은가"를 보려는 비교 대상이다. **배포하지 않는다.**

```bash
cd api
pip install -r requirements-dev.txt -r requirements-ner.txt
MODEL_VERSION=baseline uvicorn app.main:app --port 8000 --no-access-log
```

- 첫 실행만 인터넷이 필요하다. Hugging Face에서 고정 커밋의 파일 6개(약 57MB, 피클 `.bin` 제외)를 HF 기본 캐시(`~/.cache/huggingface/hub`)에 받고 `model-baseline.sha256`과 대조한다. 그 뒤로는 캐시만 쓴다(인터넷 없어도 뜬다).
- 캐시도 인터넷도 없으면 약 40초 재시도한 뒤 `MODEL_LOAD_FAILED`로 끝난다.
- `목록에 없는 파일`·`sha256 불일치`로 멈추면 `~/.cache/huggingface/hub/models--Leo97--KoELECTRA-small-v3-modu-ner` 폴더를 지우고 다시 띄운다(같은 모델을 `hf download`로 통째로 받았거나 캐시가 깨진 경우).
- 적재가 끝나면 `/health`의 `model_sha256`이 `c7613112988b`다.
- Docker 이미지에는 넣지 않았다(가중치 없음, `HF_HUB_OFFLINE=1`). 이미지에 `MODEL_VERSION=baseline`을 주면 적재에 실패해 재시작만 반복한다.
- 캐시에 모델이 있으면 `pytest`가 기준선 실제 모델 테스트까지 돈다.

### 쓴 모델과 출처

| 항목 | 내용 |
| --- | --- |
| 모델 | [Leo97/KoELECTRA-small-v3-modu-ner](https://huggingface.co/Leo97/KoELECTRA-small-v3-modu-ner), 커밋 `bb9d562674e260712d9779f140ff5564a9e44d36`(2023-04-07, 12/3 기준 최신과 같음) |
| 카드 기재 내용 | 베이스 monologg/koelectra-small-v3-discriminator, 학습 데이터 국립국어원 모두의 말뭉치 "개체명 분석 말뭉치 2021"(카드 첫머리에는 "unknown dataset"이라 카드 본문 기준), TTA 15개 태그, 카드 검증 F1 0.834 |
| 크기 | 1,406만 파라미터(56MB). v1은 6,750만(270MB) |
| 쓰는 태그 | 15개 중 PS(인물)만 NAME으로. 나머지(LC 장소·OG 기관 등)는 버린다 |
| 라이선스 | 모델 카드에 라이선스 표기가 없다(12/3 확인). 그래서 가중치를 레포·S3·이미지에 넣지 않고 각자 HF에서 받는다. 말뭉치 이용 약정 원문은 확인하지 못했다 |
| 무결성 | `model.safetensors`는 HF가 공개한 sha256과, 나머지 5개는 HF 저장소의 git 해시와 대조했다(12/3) |

고른 이유: HF 검색에서 다운로드가 가장 많은 한국어 NER(12/3 기준 HF 최근 30일 약 13.9만)이고, 작아서 1 vCPU에서도 빠르다. 다른 후보였던 KLUE NER 학습 모델(ScatterRaven/klue-ner-koelectra)은 다운로드가 적고(403) 크기가 8배라 쓰지 않았다.

### 입력 방식 — 8토큰 창

이 모델은 한 번에 넣는 글이 길수록 이름을 놓친다. v1처럼 160토큰 창으로 넣으면 지어낸 긴 글에서 이름을 절반쯤만 잡는다. 모델 카드에는 학습 때 입력 길이가 적혀 있지 않아서, 가짜 글로 재서 정했다. 공개 모델을 불리하게 돌리면 비교가 공정하지 않기 때문이다.

**측정 데이터(12/3, 평가셋은 보지 않음):** Faker ko_KR(seed 11), 문장틀 10개로 만든 5,000자 글 4종. 문장 사이를 마침표·줄바꿈·공백만·쉼표만으로 이었다. 이름 수는 각각 259·284·294·272개. 숫자는 이름 전체를 덮은 비율이다. 스크립트는 레포에 넣지 않았다.

| 라운드 | 설정 | 마침표 | 줄바꿈 | 공백만 | 쉼표만 |
| --- | --- | --- | --- | --- | --- |
| 1 | 문장 단위 + 160토큰 창 | 0.97 | 0.94 | 0.52 | 0.57 |
| 1 | 32토큰 창만 | 0.85 | 0.84 | 0.84 | 0.90 |
| 1 | 24토큰 창만 | 0.89 | 0.91 | 0.88 | 0.92 |
| 1 | 문장 단위 + 32토큰 창 | 0.97 | 0.94 | 0.84 | 0.90 |
| 1 | 문장 단위 + 24토큰 창 | 0.97 | 0.94 | 0.88 | 0.92 |
| 2 | 문장 단위 + 20토큰 창 | 0.97 | 0.94 | 0.89 | 0.94 |
| 2 | 문장 단위 + 16토큰 창 | 0.98 | 0.96 | 0.91 | 0.97 |
| 2 | 문장 단위 + 12토큰 창 | 0.98 | 0.96 | 0.90 | 0.95 |
| 2 | 문장 단위 + 8토큰 창 | 0.98 | 0.97 | 0.93 | 0.96 |
| 참고(검수 뒤) | 160토큰 창만(v1과 같은 방식) | 0.54 | 0.48 | 0.52 | 0.57 |
| 3 | 16토큰 창만 | 0.94 | 0.95 | 0.91 | 0.97 |
| 3 | 12토큰 창만 | 0.95 | 0.95 | 0.90 | 0.95 |
| 3 | **8토큰 창만 (채택)** | **0.95** | **0.95** | **0.93** | **0.96** |

고른 과정(있는 그대로):
- 처음 관찰은 다른 가짜 글(seed 7, 문장틀 7개)에서 160토큰 창 0.54 → 문장 단위 0.94였다.
- 1라운드 전에 "4종 모두 0.95 이상인 것 중 가장 단순한 것"으로 정했는데 해당이 없었다.
- 2라운드 전에 "4종 중 최저값이 가장 높은 것, 같으면 창이 큰 쪽"으로 바꿨고, 문장 단위 + 8토큰 창을 골랐다.
- 검수에서 "문장 분리 없이 8토큰 창만"이 최저값 0.93으로 같다는 지적을 받았다. 공백만·쉼표만 글에는 문장 경계가 없어서 두 설정이 같은 계산을 하니 동률은 우연이 아니다. 첫 규칙의 "가장 단순한 것"을 따라 8토큰 창만으로 바꿨다.
- 문장 단위 + 8토큰 창은 마침표·줄바꿈 글에서 0.02~0.03 높다. 같은 이름끼리 짝지어 봐도 우연이 아니다(문장 단위 쪽만 잡은 이름 11·6개, 8토큰 창만 잡은 이름 1·0개, McNemar 정확검정 p≈0.006·0.03). 그래도 설정을 세 번째로 바꾸지 않고 첫 규칙대로 8토큰 창만 쓴다. 그 손해는 아래 "한계"에 적었다.
- 창은 3토큰씩 겹친다. 8은 `[CLS]`·`[SEP]`를 포함한 길이라 본문은 6토큰이다.

### 기준선의 한계와 채점할 때 볼 것

- 공백만 이은 글에서 0.93. 위 측정에서 더 돌리지 않았다(같은 가짜 글에 맞추는 튜닝이 된다).
- 문장부호가 있는 글에서는 문장 단위 + 8토큰 창보다 이름을 0.02~0.03 덜 잡는다(위 "고른 과정"). 기준선이 그만큼 불리할 수 있다.
- 오탐: 이름이 아닌 말을 PS로 잡는다. "이 건은 {이름} 과장님…" 가짜 문장 40개 중 32개에서 "이 건"을 이름으로 가렸다. 공개 모델 그대로 두고 걸러내지 않는다.
- **주소 정규식이 이름을 이긴다(명세 마스킹 규칙 1 그대로).** "수령인 이민구 서울 강남구 테헤란로 123"은 "이민구"까지 주소로 가려져 NAME은 오답(wrong_type)이 된다. 노출은 없다. 반대로 이름을 앞세우면 이 모델이 "세종대로"의 "세종", "퇴계로"의 "퇴계"를 PS로 잡아 주소 후보가 통째로 버려져 주소가 노출돼서 그렇게 하지 않았다.
  - 이 손해는 채점 결과에서 세어 각주로 단다: NAME 오류 중 `kind`가 `wrong_type`·`partial`이고 `pred_types`에 ADDRESS가 든 건수(`sum(1 for e in r["errors"] if e["type"] == "NAME" and e["kind"] in ("wrong_type", "partial") and "ADDRESS" in e["pred_types"])`).
  - 주소 구간은 v0과 같은 함수라 `wrong_type` 건수는 v0과 같아야 한다. `partial`은 기준선에서만 생길 수 있다(v0은 NAME 예측이 없어서 이름 일부만 주소와 겹치면 `miss`로 센다).
- 기준선의 ADDRESS·RRN·PHONE·EMAIL·ACCOUNT는 v0과 같은 함수에 같은 입력이라 **점수가 v0과 같아야 정상**이다. 다르면 채점 실수다. 기준선과 v0의 차이는 NAME 칸뿐이다.
- 처리 시간은 비교하지 않는다(창이 작아 창 수가 많다). dev 검수 실측(1스레드, 다른 작업이 CPU를 쓰는 중이라 비율만 의미): 5,000자 가짜 문장 7.4초(v1 14.8초), `'a.'`×2,500 5.3초(v1 14.0초), `漢`×5,000 11.0초(v1 16.4초).

## Docker (v1)

1. 모델 받기 — S3 `models/*` 읽기 권한이 있는 키(`garim-train-uploader` 또는 관리자)로:
   ```bash
   aws s3 cp "s3://$S3_BUCKET/models/pii-ner/v1/" api/models/pii-ner/v1/ --recursive
   ```
   6개(SHA256SUMS·config.json·metrics.json·model.safetensors·tokenizer.json·tokenizer_config.json)를 **전부** 받는다. 키를 이미지에 넣지 않으려고 빌드 밖에서 받는다.
2. 빌드 — `docker build --platform linux/amd64 -t garim:v1 api`
   - 파일이 `model-v1.sha256`과 다르거나, 빠지거나, 목록에 없는 파일이 끼면 빌드가 멈춘다.
   - 이미지 약 2.2GB(PyTorch CPU 판 + 모델 270MB). 비루트 사용자(uid 10001)로 돈다.
3. 확인 — `docker run --rm --init -p 8000:8000 garim:v1` 뒤 `curl localhost:8000/health` → `"model_sha256": "4276eab495b5"`(model.safetensors sha256 앞 12자리, SHA256SUMS의 그 줄과 같다).

### ECS·Fargate에 올릴 때 (승하)

- 컨테이너 포트 8000. 이미지에 `MODEL_VERSION=v1`, `MODEL_DIR`, `OMP_NUM_THREADS=1`이 들어 있다. 2 vCPU로 올리면 Task Definition에서 `OMP_NUM_THREADS=2`로 바꾼다.
- Task Definition에 넣을 것: 환경 변수 `S3_BUCKET`, `DDB_TABLE`(기본 `garim-requests`), `AWS_REGION`(기본 `ap-northeast-2`), 비밀 `API_KEY`(SSM Parameter Store SecureString → `secrets`의 `valueFrom`, ASCII 문자만. 아니면 서버가 안 뜬다). 선택 `MAX_QUEUE`(기본 6).
  - ECS 위에서(`ECS_CONTAINER_METADATA_URI_V4`가 있으면) `S3_BUCKET`이나 `API_KEY`가 비어 있으면 서버가 뜨지 않는다(종료 코드 1, "ECS에서는 S3_BUCKET과 API_KEY가 둘 다 있어야 합니다."). 설정 하나를 빠뜨리면 저장이나 인증이 소리 없이 꺼진 채 정상 응답하게 되는 걸 막는다.
  - AWS 호출은 연결 1초·읽기 2초, 최대 2번 시도. 요청 하나에 DynamoDB 2번 + S3 1번이라 최악 약 18초다. 실패하면 500 `INTERNAL_ERROR`(로그 `exception`에 `ClientError` 등 클래스 이름만).
- CMD에 `--timeout-keep-alive 65`가 들어 있다. ALB 유휴 제한(기본 60초)보다 길어야 uvicorn이 먼저 닫은 연결로 ALB가 요청을 보내는 502가 안 난다. ALB 유휴 제한을 바꾸면 이 값도 +5초로 바꾼다. 로컬에서 같은 연결로 10초 뒤 다시 보냈을 때 기본값(5초)은 끊기고 65초는 이어졌다.
- 처리 중 1건 + 대기 `MAX_QUEUE`건을 넘는 `/mask`·`/mask/file` 요청은 본문을 읽기 전에 503 `SERVER_BUSY` + `Retry-After: 2`로 바로 돌려보낸다. 6은 #32의 잠정값이다. 저장도 슬롯을 잡은 채 돌아서 시간 식은 (MAX_QUEUE+1) × 최악 추론 + 최악 저장 ≤ ALB 유휴 제한 60초다. 로컬 숫자로는 5,000자 보통 글(4.6초)이면 7 × 4.6 + 18 ≈ 50초로 들어오지만, 한자만 5,000자(8초)에 AWS 저장까지 최악이면 7 × 8 + 18 = 74초로 넘는다. Fargate에서 추론·저장 시간을 재서 N을 확정한다(docs/cloud-ops-plan.md 2절).
- 서버가 먼저 뜨고 모델은 백그라운드로 적재한다. 적재 중 `/health`는 503 loading, `/mask`는 503 `MODEL_NOT_READY`.
  - `docker run --cpus=1 --memory=2g` 실측 적재 4.3초. 컨테이너 헬스 체크 예: `CMD-SHELL, python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"`(503이면 실패로 끝남), startPeriod 60초 이상.
- 적재에 실패하면(파일 sha256 불일치 등) `{"event": "MODEL_LOAD_FAILED", "exception": ..., "message": ...}` 한 줄을 남기고 종료 코드 1로 끝난다. 성공하면 `{"event": "MODEL_LOADED", "model_sha256": ..., "load_ms": ...}`. 두 줄 다 `status` 필드가 없어서 success/error 지표 필터에 안 잡힌다.
- 1 vCPU·2GB 실측(`docker run --cpus=1 --memory=2g --memory-swap=2g`, 스왑을 끈 게 Fargate와 같은 조건. 처리 시간 `latency_ms`):

  | 입력 | 300자 | 1,000자 | 2,000자 | 5,000자 | 5,000자 최악(한자만) |
  | --- | --- | --- | --- | --- | --- |
  | 1 vCPU | 0.13초 | 0.55초 | 1.1초 | 3.2초 | 8.0초 |

  2 vCPU(`OMP_NUM_THREADS=2`)는 5,000자가 약 1.5배 빠르다. 메모리는 한자 5,000자 8건 동시 × 3번에서 최대 0.8GB(두 번 잰 값 0.69GB·0.79GB).
- 추론은 전용 스레드 하나에서 한 번에 하나씩 한다. 동시에 여러 건 돌리거나 요청 스레드마다 번갈아 돌리면 메모리가 2GB를 넘어 컨테이너가 죽었다(OOMKilled, 이때는 요청 로그도 안 남는다). 동시에 들어온 요청은 순서를 기다리고, 그 시간도 `latency_ms`에 들어간다. `/health`는 기다리지 않는다.
- 로그에서 JSON이 아닌 줄은 uvicorn 안내·경고 줄뿐이다(시작·종료, "Invalid HTTP request received.", WebSocket 업그레이드 요청을 받았을 때의 "Unsupported upgrade request." 등). 입력은 안 섞이고 `status` 필드가 없어 지표 필터에 안 걸린다.
- Task Definition에 `initProcessEnabled: true`를 켠다(로컬은 `docker run --init`). uvicorn이 PID 1이면 시작 직후 약 1초 안에 온 종료 신호(SIGTERM)를 놓쳐 stopTimeout까지 기다렸다가 강제 종료된다.
- 종료 신호를 받으면 처리 중·대기 중 요청을 다 끝내고 내려간다. 5,000자 요청이 4건 넘게 줄 서 있으면 기본 stopTimeout 30초를 넘어 강제 종료될 수 있다. 줄은 최대 `MAX_QUEUE`+1건이라 stopTimeout을 (`MAX_QUEUE`+1) × 최악 처리 시간 이상으로 두면 된다(Fargate 최대 120초).

### 부하 테스트

`loadtest/locustfile.py`는 Faker 가짜 문장(300·1,000·5,000자를 같은 비율로)만 `/mask`로 보낸다. `SERVER_BUSY`는 실패로 따로 세고 `Retry-After`만큼 기다린 뒤 다음 요청을 보낸다.

```bash
python -m venv .venv-load && .venv-load/Scripts/pip install -r api/loadtest/requirements.txt   # 리눅스·맥은 .venv-load/bin/
GARIM_API_KEY=<키> .venv-load/Scripts/locust -f api/loadtest/locustfile.py --host http://<주소> --headless -u 20 -r 2 -t 90s --csv out/run
```

12/2 로컬 실측(`docker run --cpus=1 --memory=2g --memory-swap=2g`, 로컬 모드, locust도 같은 PC. 응답 시간은 locust 기준이라 위 `latency_ms` 표보다 길다):

| 동시 사용자 · 90초 | 성공 | 성공 응답 시간 | `SERVER_BUSY` |
| --- | --- | --- | --- |
| 1명 (60초) | 22건 | 300자 0.19초 · 1,000자 1.0초 · 5,000자 4.6초 | 0 |
| 20명, `MAX_QUEUE`=6 | 48건 | p95 12~15초, 최대 20초 | 339건 (중간값 3ms에 거절) |
| 20명, 대기 상한 없음 | 46건 | 중간값 33초, 최대 45초(시간이 갈수록 늘어남) | 0 |

- 태스크 1개가 처리하는 양은 대기 상한과 상관없이 초당 약 0.5건이다. 늘리려면 태스크 수를 늘려야 한다(오토스케일링).
- 대기 상한이 없으면 줄이 계속 길어져 곧 ALB 유휴 제한 60초를 넘는다(504). 상한이 있으면 받은 요청은 정해진 시간 안에 끝나고 나머지는 바로 거절된다.
- 20명 부하 중에도 `/health` 80번이 전부 200, 최대 0.05초였다. 메모리 최대 538MB, OOM 없음.

### 채점할 때 (경화)

- `/health`가 200(`"model_loaded": true`)이 된 다음에 보낸다. 적재 중에는 503 `MODEL_NOT_READY`다.
- 200이 아닌 응답은 빈 예측으로 세지 말고 다시 보낸다. 응답의 `model_version`이 채점하려는 버전인지 확인한다(`MODEL_VERSION`을 빈 값으로 두면 v0으로 뜬다).
- 요청은 하나씩 보내도 된다(서버도 하나씩 처리한다). 5,000자 가까운 글은 1 vCPU에서 최대 8초쯤 걸리니 timeout은 60초 이상.
- 로컬에서 띄우면 `API_KEY`·`S3_BUCKET`이 비어 있어 키 없이 보내고 아무것도 저장되지 않는다. 503 `SERVER_BUSY`가 오면 `Retry-After`초 뒤 다시 보낸다(하나씩 보내면 안 생긴다).
- 기준선은 `MODEL_VERSION=baseline`으로 띄우고 `/health`의 `model_sha256`이 `c7613112988b`인지 본다. 결과의 `model_version`이 전부 `baseline`이어야 한다. 기준선의 주소·번호 칸 점수가 v0과 다르면 채점 실수다(위 "기준선").

## 명세(docs/api-spec.md)와 다르거나 명세에 없는 동작

- **v0 주소 정규식은 명세 0절의 "도로명"보다 넓다.** 도로명+건물번호에 더해 지번(시·도나 시·군·구 하나 이상 + 동·가·리·마을·읍·면 + 번지)도 잡는다. 시·도·구 없는 도로명 단독("테헤란로 123")도 잡는다(명세 7절 예시 정답).
- 주소 경계는 넓게 잡는다(7절 "넓어도 맞음"). 그래서 시·군·구로 끝나는 앞 단어가 주소에 들어간다. 이름("수령인 이민구 서울 강남구 …")도, 붙여 쓴 말("주소는서울시…")도 그렇다. v0에서는 어차피 가려지지만, 기준선에서는 마스킹 규칙 1(정규식 우선) 때문에 NER 이름이 주소로 가려져 NAME 오답이 된다. 노출은 없어서 그대로 둔다(위 "기준선의 한계와 채점할 때 볼 것").
- "로·길 + 숫자" 꼴의 일상어("가는길 10", "본사로 2 영업일")는 주소로 잡힐 수 있다. 뒤에 단위(개·명·분·원·~ 등)가 붙거나, "전화로·바로·주로"처럼 흔한 말이거나, 대표번호(1588-…)거나, 0으로 시작하면 거른다.
- 주소와 번호(전화 등)가 겹치면 번호가 이긴다. 주소에서 번호 구간만 빼고 남긴다(통째로 버리면 주소가 노출된다). 번호 앞 조각은 괄호 꼬리 안이면 그 괄호 앞까지, 번호 뒤 조각은 동·호·층이 있을 때만 주소로 남긴다("…123 (010-…) 101동 202호" → `[주소] ([전화번호]) [주소]`).
- 도로명 앞에 동이 오면("서울시 강남구 역삼동 테헤란로 123") 도로명부터 잡는다. 아파트·동호수만 있는 문장("래미안 101동 1203호")은 주소로 안 본다.
- `/results/{id}`는 로컬 모드에서도 id가 UUID v4가 아니면 404가 아니라 422 `INVALID_REQUEST_ID`다(명세 3절 "항상 404"와 다름).
- `/mask/file`에서 파일 칸이 빠지는 등 형식이 틀리면 422 `INVALID_REQUEST`다(명세 2절 오류 목록에는 없고 5절 표에는 있음).
- `/mask/file`에 `request_id`를 빈 글자로 보내면 안 보낸 것으로 보고 서버가 새 id를 만든다(JSON `/mask`의 `""`는 422 `INVALID_REQUEST_ID`).
- FastAPI 기본 문서 페이지 `/docs`·`/openapi.json`이 열려 있다(`API_KEY`가 있으면 이것도 키가 필요하다). 요청 로그에는 남기지 않는다.
- (명세 v0.3 초안) `API_KEY`가 있으면 `/health`를 뺀 모든 주소에 `X-API-Key` 헤더가 필요하다. 없거나 틀리면 401 `INVALID_API_KEY`. 없는 주소도 404가 아니라 401이다.
- (명세 v0.3 초안) 503 `SERVER_BUSY` + `Retry-After: 2`(위 "ECS·Fargate에 올릴 때").
- 401 `INVALID_API_KEY`·503 `SERVER_BUSY`는 본문을 읽기 전에 거절해서 응답 `request_id`가 보낸 값이 아니라 서버가 새로 만든 값이다. 요청 로그의 `endpoint`는 null이다(라우터에 닿기 전이라 경로 모양을 모른다).
- S3 마스킹본 경로의 날짜는 UTC(`created_at`과 같은 기준)다. 한국 시각 오전 9시 전 요청은 전날 날짜 폴더에 들어간다.
- 저장 순서: DynamoDB에 `status: PENDING`으로 request_id를 차지(없거나 PENDING일 때만 쓰는 조건부 쓰기) → S3 마스킹본 → 같은 기록을 `SUCCESS`로 덮어씀. 409는 이미 `SUCCESS`인 id에만 난다.
  - S3가 실패하면 500이고 기록은 PENDING으로 남는다. 같은 id로 다시 보내면 정상 처리된다(PENDING인 동안 `/results`는 404).
  - 첫 쓰기가 실제로는 성공했는데 응답만 늦어 SDK가 다시 보내도 자기 PENDING이라 409가 안 난다.
  - 세 번 다 PutItem이라 작업 역할 권한(PutItem·GetItem)은 그대로다. 같은 id가 동시에 두 번 오면 둘 다 처리되고 나중 것이 남는다(클라이언트가 id를 재사용하는 경우라 막지 않음).
- 404·405 오류 코드는 `NOT_FOUND`·`METHOD_NOT_ALLOWED`다(명세 코드표에 없어서 HTTP 상태 이름을 씀).
- 주소 끝 슬래시(`/mask/`)는 다른 주소로 넘기지 않고 404다.
- `/health`는 성공 요청과 v1·기준선 적재 중 503 loading에 요청 로그를 남기지 않는다(ECS 헬스 체크가 로그와 지표를 덮지 않게). `/health`로 온 다른 오류(405 등)는 남긴다.
- 마스킹 규칙 2의 "공백"에는 줄바꿈도 들어간다. 번호 두 개가 줄바꿈으로만 떨어져 있으면 하나로 합친다.
- (명세 4절) v1·기준선 모델 적재에 실패하면 503으로 떠 있지 않고 프로세스가 끝난다(위 "ECS·Fargate에 올릴 때").
- (명세 1절) `latency_ms`에는 앞 요청의 추론이 끝나길 기다린 시간도 들어간다.

### v1(NER)에서

- 긴 글은 학습 길이(160토큰) 창으로 나눠 넣는다. 이웃 창은 48토큰씩 겹치고, 겹친 토큰은 창 가운데에 가까운 쪽 예측을 쓴다.
- 마스킹 규칙 1로 NER 구간을 자른 뒤, 남은 조각 양끝 공백은 떼고 글자·숫자가 없는 조각(" )" 등)은 버린다.
- 모델에 넣는 사본에서만 글자를 1:1로 바꾼다(위치는 원문 그대로). 토크나이저 어휘에 없는 글자가 낱말에 하나라도 끼면 낱말 전체가 `[UNK]` 하나가 돼서 그 안의 이름을 못 보기 때문이다("김민수님😊").
  - 어휘에 없는 한글 음절(윰·똠 등) → 받침을 뗀 음절, 전각 숫자·대시 → ASCII(정규식과 같은 표), 이름 사이 가운뎃점 ㆍ → ·.
  - 토크나이저가 따로 떼는 글자(문장부호·한자)와 지우는 글자(제로폭·제어 문자)는 그대로 둔다. `[UNK]`가 돼도 그 글자 하나뿐이다. 이건 파이썬 유니코드 표가 아니라 토크나이저에 글자를 직접 넣어 보고 정한다(파이썬 3.12는 유니코드 15라 새 이모지를 미할당으로 본다).
  - 그 밖에 어휘에 없는 글자(이모지·기호·호환 자모 ㅔ·ㅐ·가나·원 문자 등) → 공백.
- 한계: 이름에 자모 채팅체가 붙으면 일부 노출된다. 지어낸 이름 100개 실측(dev 검수): `{이름}야ㅍㅇㅌ` 4, `{이름}ㅃㅃ` 3, `⑧{이름} ⑨{이름}` 2, `ㅊㅋ{이름}님` 2. 공백으로 바꾸기 전(낱말 전체 `[UNK]`)보다는 문장틀 10개 합 100 → 11로 줄었다.
- 한계: 어휘에 없는 한자는 `[UNK]` 한 글자가 돼서 한자 이름 일부가 안 가려질 수 있다. 한자 이름 12개 × 문장틀 2개 = 24문장 중 8문장에 안 가려진 글자가 남았다(어휘에 있는 한자는 金·朴·林·韓 등 몇 자뿐).
- 띄어쓰기 없이 1,000자 넘게 붙여 쓴 낱말은 통째로 `[UNK]` 하나가 된다(토크나이저 기본 100자에서 올림. 더 올리면 토큰화가 낱말 길이 제곱으로 느려진다).
- 같은 종류 NER 토큰 사이가 공백이나 제로폭 문자(U+200B 등)뿐이면 한 구간으로 붙인다.
- 한계: 자모를 풀어 쓴(NFD) 한글은 모델이 못 읽는다(일부 맥·PDF 복사본). 평가셋은 보통 NFC라 따로 처리하지 않았다.
