# scripts

| 스크립트 | 하는 일 |
| --- | --- |
| `aws-setup.sh` | AWS 기본 자원 (S3, DynamoDB, ECR, 로그 그룹, IAM 사용자·역할) |
| `aws-deploy-base.sh` | 배포 선행 자원 (보안 그룹, 게이트웨이 엔드포인트, ECS 클러스터, SSM API 키) |
| `aws-deploy-up.sh` | **켜기** (요금 시작): ALB · 대상 그룹 · WAF · Task Definition · ECS Service · 자동 확장. `DRY_RUN=1`이면 할 일만 출력 |
| `aws-deploy-down.sh` | **끄기**: 시간당 요금 나가는 것만 삭제 (Service · ALB · 대상 그룹 · WAF · 자동 확장 · 알람). 켜져 있던 시간·ALB 비용 출력. 덜 지워지면 종료 코드 1 |
| `aws-monitoring.sh` | 로그 지표 필터 4개 · SNS 알림 · 대시보드 `garim` · 알람 2개 (#17). 켜기 스크립트가 끝에서 자동으로 부름 |
| `release_manifest.py` | 배포 버전 기록: Git 커밋, model_version, 모델 sha256, 학습 데이터 버전, ECR 태그·digest·스캔, Task Definition |
| `verify_release.py` | manifest를 실제 상태와 대조. **FAIL이 하나라도 있으면 종료 코드 1 → 배포하지 않음** |

AWS 스크립트는 `AWS_PROFILE=garim`(운영자 계정)으로 실행하고, 셸 스크립트는 `bash`로 실행합니다(zsh에서 변수 쪼개기가 다름).

## 배포 순서 (#18)

```bash
pip install -r scripts/requirements.txt          # boto3
TAG=v1-$(git rev-parse --short HEAD)
# 1) 이미지 빌드 · ECR push (태그 $TAG). ECR이 IMMUTABLE이라 같은 태그로 다시 push하면 거절됨
# 2) 켜기 전 검증: 커밋 · 모델 sha256 · ECR digest · 스캔. PASS인 태그만 켬
AWS_PROFILE=garim python scripts/release_manifest.py --tag $TAG
AWS_PROFILE=garim python scripts/verify_release.py releases/$TAG.json
# 3) 켜기 (Task Definition 등록 · Service · 모니터링까지)
AWS_PROFILE=garim bash scripts/aws-deploy-up.sh $TAG --yes
# 4) 켠 뒤 검증: Task Definition + 떠 있는 모델(/health). FAIL이면 쓰지 않고 끄기
#    커밋은 태그 v1-<커밋>에서 읽는다. 빌드 뒤 main이 바뀌어도 HEAD가 아니라 이미지를 빌드한 커밋이 기록됨
AWS_PROFILE=garim python scripts/release_manifest.py --tag $TAG --task-def garim:<리비전>
AWS_PROFILE=garim python scripts/verify_release.py releases/$TAG.json --health-url http://<ALB 주소> --write
```

## verify_release.py 검사 항목

| 묶음 | 검사 | 실패하면 |
| --- | --- | --- |
| git | 커밋이 origin/main에 있음 | 머지 안 된 브랜치로 빌드함 |
| model | manifest 모델 sha256 = 커밋의 `api/model-v1.sha256` = S3 `models/pii-ner/v1/SHA256SUMS` | 모델이 바뀌었거나 다른 모델로 빌드 |
| image | ECR에 그 digest가 있고 태그가 같은 digest | 태그를 덮어씀 |
| scan | ECR 스캔 완료, CRITICAL 0 (HIGH는 WARN) | 알려진 심각 취약점 |
| taskdef | 이미지 digest 고정, `MODEL_VERSION`, 1 vCPU·2GB, `API_KEY`는 SSM `secrets`(환경 변수 평문 X), `S3_BUCKET`, `initProcessEnabled`, 헬스 체크 startPeriod ≥ 60, 역할 이름, `MAX_QUEUE` 1~4 (없으면 코드 기본값 6이라 FAIL) | ECS에서 서버가 안 뜨거나 설정 누락 (api/README "ECS·Fargate에 올릴 때") |
| health | (`--health-url`) `/health`의 `model_version`·`model_sha256` = manifest | 다른 모델이 떠 있음 |

## 켜기 · 끄기 (비용 줄이기)

ALB·WAF는 Task가 0개여도 시간당 요금이 나와서, **쓸 때만 켜고 끝나면 바로 끕니다** (docs/cost-estimate.md).

```bash
AWS_PROFILE=garim DRY_RUN=1 bash scripts/aws-deploy-up.sh v1-33e6153        # 미리 보기 (무료)
AWS_PROFILE=garim bash scripts/aws-deploy-up.sh v1-33e6153 --yes            # 켜기 → 끝에 ALB 주소 출력
WAF_MODE=count AWS_PROFILE=garim bash scripts/aws-deploy-up.sh v1-33e6153 --yes   # 부하 테스트(한 IP에서 많이 보냄)
AWS_PROFILE=garim bash scripts/aws-deploy-down.sh --yes                     # 끄기
```

- 켤 때마다 **ALB 주소가 바뀝니다** → 저장소 루트 `.env`의 `GARIM_API_URL` 갱신 (`ui/.env`는 만들지 않기: 있으면 UI가 루트 `.env`를 안 읽음)
- 기본값: Task 2개, 자동 확장 2~6(CPU 50%), `MAX_QUEUE=4`, WAF IP당 5분 300건 차단 (#32). 환경 변수로 바꿀 수 있음(스크립트 머리말)
- 끄기는 보안 그룹·클러스터·ECR·SSM 키·Task Definition·로그·S3·DynamoDB·대시보드·지표 필터·SNS를 남깁니다. 발표 후 전체 정리는 #20

## 모니터링 (#17)

```bash
AWS_PROFILE=garim DRY_RUN=1 bash scripts/aws-monitoring.sh   # 미리 보기
AWS_PROFILE=garim bash scripts/aws-monitoring.sh             # 지금 상태로 만들기·갱신 (켜기 스크립트가 자동으로 부름)
```

- 로그 지표 필터(네임스페이스 `GARIM`): `SuccessCount`, `ErrorCount`(401·422 포함), `BusyCount`(SERVER_BUSY), `LatencyMs`(성공 요청만)
- 대시보드 `garim`: ALB 요청 수 · p50/p95 · 5xx · 정상 Task 수, ECS CPU·메모리, 로그 지표, WAF 차단, 알람 상태
- 알람(ALB가 켜져 있을 때만): `garim-5xx-rate` (대상+ALB 5xx / 요청 > 5%), `garim-p95-latency` (p95 > 10초). 잠정값 → 부하 테스트 뒤 `ALARM_5XX_PCT`, `ALARM_P95_SEC`로 조정
- 알림 메일: `.env`에 `ALERT_EMAIL=`(레포에 적지 않음) 넣고 다시 실행 → 받은 메일에서 Confirm subscription
- ALB·대상 그룹은 켤 때마다 새로 생겨서 대시보드·알람을 켤 때마다 다시 만듭니다. 끄면 알람만 지우고 대시보드는 마지막 그래프를 남겨서 **끈 뒤에도 캡처할 수 있습니다**

