# scripts

| 스크립트 | 하는 일 |
| --- | --- |
| `aws-setup.sh` | AWS 기본 자원 (S3, DynamoDB, ECR, 로그 그룹, IAM 사용자·역할) |
| `aws-deploy-base.sh` | 배포 선행 자원 (보안 그룹, 게이트웨이 엔드포인트, ECS 클러스터, SSM API 키) |
| `release_manifest.py` | 배포 버전 기록: Git 커밋, model_version, 모델 sha256, 학습 데이터 버전, ECR 태그·digest·스캔, Task Definition |
| `verify_release.py` | manifest를 실제 상태와 대조. **FAIL이 하나라도 있으면 종료 코드 1 → 배포하지 않음** |

AWS 스크립트는 `AWS_PROFILE=garim`(운영자 계정)으로 실행하고, 셸 스크립트는 `bash`로 실행합니다(zsh에서 변수 쪼개기가 다름).

## 배포 순서 (#18)

```bash
pip install -r scripts/requirements.txt          # boto3
TAG=v1-$(git rev-parse --short HEAD)
# 1) 이미지 빌드 · ECR push (태그 $TAG, 같은 태그 재사용 금지)
# 2) manifest 만들고 검증 (이미지 단계)
AWS_PROFILE=garim python scripts/release_manifest.py --tag $TAG
AWS_PROFILE=garim python scripts/verify_release.py releases/$TAG.json
# 3) Task Definition 등록(이미지는 garim@<digest>로) → manifest 다시 만들고 검증
AWS_PROFILE=garim python scripts/release_manifest.py --tag $TAG --task-def garim:<리비전>
AWS_PROFILE=garim python scripts/verify_release.py releases/$TAG.json        # PASS일 때만 Service 업데이트
# 4) 배포 뒤 떠 있는 모델까지 확인하고 결과 기록
AWS_PROFILE=garim python scripts/verify_release.py releases/$TAG.json --health-url http://<ALB 주소> --write
```

## verify_release.py 검사 항목

| 묶음 | 검사 | 실패하면 |
| --- | --- | --- |
| git | 커밋이 origin/main에 있음 | 머지 안 된 브랜치로 빌드함 |
| model | manifest 모델 sha256 = 커밋의 `api/model-v1.sha256` = S3 `models/pii-ner/v1/SHA256SUMS` | 모델이 바뀌었거나 다른 모델로 빌드 |
| image | ECR에 그 digest가 있고 태그가 같은 digest | 태그를 덮어씀 |
| scan | ECR 스캔 완료, CRITICAL 0 (HIGH는 WARN) | 알려진 심각 취약점 |
| taskdef | 이미지 digest 고정, `MODEL_VERSION`, 1 vCPU·2GB, `API_KEY`는 SSM `secrets`(환경 변수 평문 X), `S3_BUCKET`, `initProcessEnabled`, 헬스 체크 startPeriod ≥ 60, 역할 이름. `MAX_QUEUE` 없으면 WARN | ECS에서 서버가 안 뜨거나 설정 누락 (api/README "ECS·Fargate에 올릴 때") |
| health | (`--health-url`) `/health`의 `model_version`·`model_sha256` = manifest | 다른 모델이 떠 있음 |
