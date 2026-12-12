# GARIM

LLM에 보내기 전에 개인정보를 가리는 마스킹 API입니다. 클라우드컴퓨팅 기말 팀 프로젝트(팀 에봉이)입니다.

상담 기록이나 계약서를 LLM에 그대로 붙여 넣으면 이름 · 전화번호 · 주민등록번호가 외부 서비스로 넘어갑니다. GARIM은 개인정보 6종을 찾아 `[이름]` 같은 표시로 바꿔 돌려줍니다. **원문은 어디에도 저장하지 않습니다.**

```
계약자 김민수(010-1234-5678)는 서울특별시 성북구 …
→ 계약자 [이름]([전화번호])는 [주소] …
```

- 번호류(주민등록번호 · 전화번호 · 이메일 · 계좌번호)는 **정규식**으로 찾습니다.
- 이름 · 주소는 직접 파인튜닝한 **한국어 NER 모델**(klue/roberta-small, NAME · ADDRESS 태그)로 찾습니다.
- FastAPI + Docker → Amazon ECR → **ECS Fargate**(서울 리전, ALB + WAF, 자동 확장 2~6)에 배포합니다.
- 가린 글은 S3에 30일 동안 두고, 처리 기록(글자 수 · 탐지 개수 · 처리 시간)은 DynamoDB에 남깁니다.

## 최종 결과 요약

| 항목 | 결과 | 근거 |
| --- | --- | --- |
| AI 품질 | v1이 평가셋 A · B 모두 목표 달성 (이름 · 주소 ≥ 0.85, 번호 4종 ≥ 0.98 → 6개 항목 모두 1.000). 공개 모델 기준선은 A 이름 0.792로 미달 | [docs/eval-results.md](docs/eval-results.md) |
| 배포 | 12/8 서울 리전 첫 배포. 켜기 4분 24초, 켜기 전후 release 검증 PASS | [docs/evidence/deploy-2026-12-08](docs/evidence/deploy-2026-12-08/README.md) |
| 처리 시간 (Fargate 1 vCPU) | 300자 0.16초 · 1,000자 0.67초 · 2,000자 1.15초 · 5,000자 3.20초 | [latency-2112.md](docs/evidence/deploy-2026-12-08/latency-2112.md) |
| 부하 (20명 · 10분) | Task 1개 고정 457건 → 자동 확장 1,374건 (3.0배). Task가 4개가 된 뒤로 거절 0건 | 위 배포 기록 |
| 장애 | 부하 중 Task 1개 강제 중지 → 1분 32초 만에 새 Task 합류, 그동안 요청 1,394건 실패 0건. 502 · 504 0건 | 위 배포 기록 |
| 비용 | 1시간 14분 켜고 $0.29 (크레딧으로 실제 청구 $0). 쓸 때만 켜고 끝나면 끕니다 | [docs/cost-estimate.md](docs/cost-estimate.md) |

## 시스템 구성도

![요청 경로](docs/architecture/1-request-path.png)

| 구성 요소 | 역할 |
| --- | --- |
| WAF | IP당 5분 300건을 넘는 요청 차단 |
| ALB | 허용한 IP에서 오는 HTTP 80만 받고, 대기가 적은 Task로 나눔. `/health` 10초마다 확인 |
| ECS Fargate | FastAPI Task 2~6개 (각 1 vCPU · 2GB). 이미지는 digest로 고정 |
| 자동 확장 | CPU 평균 50% 기준으로 Task 수 조절 |
| ECR | 컨테이너 이미지 저장, 푸시할 때 취약점 스캔 |
| SSM Parameter Store | API 키 (SecureString). Task가 뜰 때 실행 역할로 받음 |
| S3 | 가린 글 `masked/` (30일 뒤 자동 삭제), 모델 파일 · 평가셋 |
| DynamoDB | 처리 기록 `garim-requests` (원문 필드 없음) |
| CloudWatch | 로그 `/ecs/garim` (원문 없이 상태 · 글자 수 · 탐지 개수), 지표 필터 · 대시보드 · 알람 → SNS |
| IAM | 실행 역할(ECR · 로그 · SSM 읽기)과 작업 역할(S3 · DynamoDB 쓰기)을 나눔 |

S3 · DynamoDB는 게이트웨이 엔드포인트로 연결합니다. Task 보안 그룹은 ALB에서 오는 8000번만 열어, Task로 직접 접속할 수 없습니다.

<details>
<summary>요청이 몰릴 때 · 장애가 났을 때 · 켜고 끄기</summary>

**요청이 몰릴 때**: Task 하나는 동시에 5건까지만 받고(추론 1건 + 대기 4건), 6번째부터는 오래 기다리게 하지 않고 바로 `503 SERVER_BUSY`(Retry-After 2초)로 돌려보냅니다.

![요청이 몰릴 때](docs/architecture/2-under-load.png)

**장애가 났을 때**: 헬스 체크가 3번 연속 실패한 Task는 분산 대상에서 빼고 새 Task로 바꿉니다. 내려가는 Task는 하던 요청을 60초 동안 마무리합니다.

![장애가 났을 때](docs/architecture/3-failure.png)

**켜고 끄기**: release 검증을 통과한 이미지만 켭니다. 검증 항목은 커밋, 모델 sha256, 이미지 digest, ECR 스캔입니다. 시연과 테스트가 끝나면 바로 끕니다.

![켜고 끄기](docs/architecture/4-deploy-up-down.png)

</details>

### AWS 제한으로 바꾼 것

- **학습**: SageMaker 학습 인스턴스 할당량이 0이라([증빙](docs/evidence/README.md)) Kaggle GPU에서 학습했습니다.
  - 학습한 모델은 S3 `models/pii-ner/v1/`에 올리고, 이미지를 빌드할 때 sha256으로 대조합니다.
  - 배포 서버의 `/health`에서 같은 sha256을 확인했습니다.
- **HTTPS**: 도메인이 없어 ACM 인증서를 받을 수 없었습니다. 대신 ALB 보안 그룹으로 허용한 IP에서만 접속할 수 있게 했습니다.

## 구조

| 경로 | 내용 |
| --- | --- |
| [api/](api/) | FastAPI, 정규식, NER 추론, Dockerfile, 부하 테스트(locust) |
| [ui/](ui/) | Streamlit 화면 (텍스트 · 파일 가리기, 접수번호로 기록 조회) |
| [eval/](eval/) | 평가셋 채점 스크립트 (평가셋 데이터는 S3) |
| [infra/](infra/) | IAM 정책, S3 수명 주기 규칙, 자원 목록 |
| [scripts/](scripts/) | 선행 자원 생성, 켜기 · 끄기, 모니터링, release manifest · 검증 |
| [releases/](releases/) | 배포한 release manifest (`v1-33e6153`) |
| [docs/](docs/) | API 명세, 구성도, 품질 평가 결과, 비용표, 운영 계획, 배포 증빙 |

학습 템플릿과 노트북은 별도 레포(`garim-train`)에서 관리합니다. 평가셋 작성자가 학습 데이터를 보지 않게 하기 위해서입니다.

## API

| 메서드 | 경로 | 역할 |
| --- | --- | --- |
| POST | `/mask`, `/mask/file` | 텍스트 또는 .txt 파일 마스킹 (5,000자까지, 넘으면 `422 TEXT_TOO_LONG`) |
| GET | `/results/{request_id}` | 처리 기록과 마스킹본 재조회 |
| GET | `/health` | 서버 상태, 모델 적재 여부, model_version · model_sha256 |

모든 요청에 `X-API-Key` 헤더가 필요합니다. 오류 응답에도 원문은 넣지 않습니다. 자세한 내용은 [docs/api-spec.md](docs/api-spec.md)를 보세요.

## 실행

로컬 실행:

```bash
git clone https://github.com/sxnhxa/garim.git && cd garim
cp .env.example .env            # 값 채우기 (커밋 금지)

# API (v1 모델 파일은 api/README.md의 "Docker" 절 1번대로 S3에서 받아 둠)
cd api && pip install -r requirements-dev.txt -r requirements-ner.txt
MODEL_VERSION=v1 uvicorn app.main:app --port 8000 --no-access-log

# 화면 (다른 터미널, 레포 루트에서)
cd ui && pip install -r requirements.txt && streamlit run app.py
```

AWS 배포(켜기 · 끄기, 비용이 나가므로 쓸 때만 켬):

```bash
AWS_PROFILE=garim python scripts/verify_release.py releases/v1-33e6153.json   # 켜기 전 검증
AWS_PROFILE=garim bash scripts/aws-deploy-up.sh v1-33e6153 --yes               # ALB · WAF · 서비스 · 알람 생성
AWS_PROFILE=garim python scripts/verify_release.py releases/v1-33e6153.json \
  --health-url http://<ALB 주소>                                               # 켠 뒤 검증
AWS_PROFILE=garim bash scripts/aws-deploy-down.sh --yes                        # 시간당 요금이 나가는 자원 삭제
```

순서와 옵션은 [scripts/README.md](scripts/README.md)에 있습니다. 협업 규칙은 [CONTRIBUTING.md](CONTRIBUTING.md)를 보세요(main 직접 push 금지, PR + 팀원 1명 Approve 후 merge).

## 한계와 개선 방향

| 한계 | 개선 방향 |
| --- | --- |
| 자모 채팅체 · 한자 이름은 아직 드러남 | 이런 문장을 학습셋에 넣어 v2로 재학습 |
| HTTPS 없음 (도메인 없음) | 허용 IP로 대신함. 도메인이 생기면 ACM + 443 리스너 |
| 이미지 취약점 HIGH 14건 (CRITICAL 0) | 베이스 이미지 갱신 후 다시 빌드 |
| 자동 확장 첫 결정까지 5분 29초 (CPU 1분 지표 3개 + 지표 지연) | 503 거절 수 기준 확장 추가, 몰릴 시간에는 최소 Task를 미리 늘림 |

## 라이선스 / 데이터 고지

- 비상업 수업 목적 프로젝트입니다.
- 학습 데이터에 KLUE NER(CC BY-SA 4.0)을 사용합니다.
- 베이스 모델 klue/roberta-small은 모델 카드에 라이선스가 명시되어 있지 않아, 사용 범위를 비상업 수업으로 한정합니다.
- 학습 · 평가 · 테스트 · 시연에 실제 개인정보는 사용하지 않습니다 (Faker ko_KR 가짜 데이터).
