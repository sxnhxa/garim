# infra

AWS 배포 설정 (담당: 김승하)

- ECS Task Definition, IAM 정책(Task Role / Task Execution Role / 학습 전용 사용자)
- 배포 스크립트(ECR push → Fargate Service 업데이트), 자원 정리 스크립트
- 계정 ID·키 같은 값은 적지 않고 환경변수로 받음

## 기본 자원 (13주차)

`scripts/aws-setup.sh`로 만듭니다. 버킷 이름은 `.env`의 `S3_BUCKET`에서 읽고, 이미 있는 자원은 건너뛰므로 여러 번 실행해도 됩니다. 모든 자원에 `Project=garim` 태그가 붙습니다.

| 자원 | 이름 | 설정 |
| --- | --- | --- |
| S3 버킷 | `$S3_BUCKET` | 퍼블릭 액세스 차단, SSE-S3, `masked/` 30일 후 삭제, 중단된 멀티파트 업로드 7일 후 정리 ([s3-lifecycle.json](s3-lifecycle.json)) |
| DynamoDB | `garim-requests` | PK `request_id`(S), 온디맨드. 항목은 [API 명세 3절](../docs/api-spec.md) |
| ECR | `garim` | push 시 취약점 스캔 |
| CloudWatch 로그 그룹 | `/ecs/garim` | 30일 보존 |
| IAM 사용자 | `garim-train-uploader` (강선우) | `train/*`, `models/*` 업로드, `models/*` 읽기·목록 (Docker 빌드 때 모델 받기용) ([policies/train-uploader.json](policies/train-uploader.json)) |
| IAM 사용자 | `garim-api-dev` (강선우) | 로컬에서 API 저장 기능 테스트용. **Task Role과 같은 정책** ([policies/task-role.json](policies/task-role.json)) |
| IAM 사용자 | `garim-eval-uploader` (윤경화) | `eval/*`, `eval-hand/*` Put·Get·List, `models/pii-ner/*` 읽기·목록 (v1을 로컬에서 띄워 채점용) ([policies/eval-uploader.json](policies/eval-uploader.json)) |

## ECS 역할 (14주차, #15)

같은 스크립트로 만듭니다. 신뢰 정책([policies/ecs-tasks-trust.json](policies/ecs-tasks-trust.json))은 `ecs-tasks.amazonaws.com`만, 그리고 이 계정의 ECS에서 온 요청만 허용합니다.

| 역할 | 쓰는 주체 | 허용 범위 |
| --- | --- | --- |
| `garim-task-execution-role` | ECS (Task 시작 시) | ECR `garim` 이미지 pull, 로그 그룹 `/ecs/garim` 쓰기. `ecr:GetAuthorizationToken`만 리소스 지정이 안 돼서 `*` ([policies/task-execution-role.json](policies/task-execution-role.json)) |
| `garim-task-role` | FastAPI 앱 | S3 `masked/*` Put·Get, `masked/` 목록, DynamoDB `garim-requests` PutItem·GetItem ([policies/task-role.json](policies/task-role.json)) |

- Task Role에 `masked/` 목록 권한이 있는 이유: 없으면 30일 지나 지워진 마스킹본을 조회할 때 S3가 404 대신 403(AccessDenied)을 돌려줍니다. 목록 권한이 있어야 `NoSuchKey`로 구분해 `masked_text: null`로 응답할 수 있습니다 (명세 3절).
- 실행 중인 Task는 `models/`, `train/`, `eval/`에 접근하지 않습니다 (모델은 이미지 안에 포함).
- 계정의 기존 `ecsTaskExecutionRole`(4주차 실습)은 쓰지 않습니다. 관리형 정책이라 모든 ECR·로그에 접근할 수 있어서입니다.

## 공통

- 정책 JSON의 `${S3_BUCKET}`, `${AWS_ACCOUNT_ID}`, `${AWS_REGION}`은 스크립트가 실행할 때 채웁니다 (계정 ID는 레포에 적지 않음).
- 액세스 키는 스크립트가 만들지 않습니다. 콘솔에서 직접 발급해 당사자에게 전달합니다 (git, 카톡 X).
- 학습 사용자는 `eval/*`에 접근할 수 없고, 평가 사용자는 `train/*`에 접근할 수 없습니다 (평가셋·학습셋 분리). 평가 사용자의 `models/pii-ner/*` 읽기는 학습 문장이 아니라 가중치라 분리 원칙과 부딪히지 않습니다.
- **평가셋 채점은 배포본(Fargate)으로 하지 않습니다.** 배포본으로 채점하면 평가 문장의 마스킹본이 `masked/`에 남고, `masked/`는 `garim-api-dev`(강선우) 키로 읽을 수 있어서 분리가 깨집니다. v1은 로컬에서 띄워 채점합니다.

## 운영자 계정 `garim-admin` (11/30)

루트 콘솔 로그인 세션(`aws login`)이 짧게 끊겨서 운영 작업용 IAM 사용자를 따로 뒀습니다. 이 스크립트로는 만들지 않습니다.

- `AdministratorAccess`, 태그 `Project=garim`. 액세스 키는 김승하 Mac의 `garim` 프로필에만 저장 (`AWS_PROFILE=garim scripts/aws-setup.sh`)
- **발표 후 자원 정리(#20) 때 가장 마지막에 삭제**합니다 (액세스 키 → 정책 분리 → 사용자 삭제)

## 배포 선행 자원 (14주차, #36)

`AWS_PROFILE=garim scripts/aws-deploy-base.sh`로 만듭니다. 시간당 요금이 없는 것만 먼저 만들고, ALB·Task Definition·Service는 이미지가 나온 뒤 만듭니다. 결정 사항은 #32.

| 자원 | 이름 | 설정 |
| --- | --- | --- |
| 보안 그룹 | `garim-alb-sg` | HTTP 80, `.env` `ALLOWED_CIDRS`(팀원·교수님·발표장 /32)에서만. 다시 실행하면 규칙을 지우고 다시 넣음 |
| 보안 그룹 | `garim-task-sg` | 8000, `garim-alb-sg`에서 오는 것만 (Task 공인 IP로 직접 접속 불가) |
| 게이트웨이 엔드포인트 | S3, DynamoDB | 기본 VPC 라우팅 테이블, 무료 |
| ECS 클러스터 | `garim` | FARGATE·FARGATE_SPOT, Container Insights 끔(추가 요금) |
| SSM 파라미터 | `/garim/api-key` | SecureString, ASCII 43자. 실행 역할만 `ssm:GetParameters` ([policies/task-execution-role.json](policies/task-execution-role.json)) → Task Definition `secrets`로 `API_KEY` 주입 |

- 키 값은 스크립트가 출력하지 않습니다. 팀원에게 줄 때는 본인 터미널에서 `aws ssm get-parameter --name /garim/api-key --with-decryption --query Parameter.Value --output text`로 보고 직접 전달 (git·카톡 X)
- 비용은 [docs/cost-estimate.md](../docs/cost-estimate.md)

