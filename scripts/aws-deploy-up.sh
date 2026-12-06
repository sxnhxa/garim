#!/usr/bin/env bash
# GARIM 켜기 (#16, #32): ALB · 대상 그룹 · WAF · Task Definition · ECS Service · 자동 확장
#
#   ⚠️ 실행하는 순간부터 시간당 요금이 나갑니다 (docs/cost-estimate.md)
#      ALB+WAF 약 $0.043/h + Task 1개당 약 $0.062/h. 끝나면 scripts/aws-deploy-down.sh
#
# 사용:
#   AWS_PROFILE=garim DRY_RUN=1 bash scripts/aws-deploy-up.sh v1-33e6153   # 만들지 않고 할 일만 출력 (무료)
#   AWS_PROFILE=garim bash scripts/aws-deploy-up.sh v1-33e6153 --yes       # 실제로 켬
#
# 환경 변수 (기본값)
#   DESIRED=2  AS_MIN=2  AS_MAX=6  CPU_TARGET=50       #32 4번
#   MAX_QUEUE=4                                        #32 6번 (#30 재리뷰)
#   WAF_MODE=block|count  WAF_RATE_LIMIT=300           IP당 5분 요청 수. 부하 테스트 때는 WAF_MODE=count
#
# 먼저 있어야 하는 것: scripts/aws-setup.sh(역할·로그 그룹·ECR), scripts/aws-deploy-base.sh(보안 그룹·클러스터·API 키),
#   ECR에 이미지 태그, .env의 S3_BUCKET. 다시 실행하면 있는 자원은 그대로 두고 Task Definition 새 리비전으로 Service를 갱신.
set -eEuo pipefail
cd "$(dirname "$0")/.."

TAG="${1:-}"; CONFIRM="${2:-}"
[ -n "$TAG" ] || { echo "사용: $0 <이미지 태그> [--yes]   예: $0 v1-33e6153 --yes"; exit 1; }
DRY="${DRY_RUN:-0}"
if [ "$DRY" != "1" ] && [ "$CONFIRM" != "--yes" ]; then
  echo "실제로 켜려면 --yes를 붙이세요 (시간당 요금 발생). 미리 보기는 DRY_RUN=1"; exit 1
fi

# .env에서는 이 스크립트가 쓰는 값만 읽는다(#42 리뷰). 통째로 source하면 .env의 MAX_QUEUE·AWS_PROFILE 등이
# 명령줄 값을 덮어쓴다. 명령줄 환경 변수가 있으면 그게 우선
env_get() {
  [ -f .env ] || return 0
  LC_ALL=C sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" .env | tail -1 | tr -d '\r' \
    | LC_ALL=C sed -E "s/^[[:space:]]*['\"]?//; s/['\"]?[[:space:]]*$//"
}
S3_BUCKET="${S3_BUCKET:-$(env_get S3_BUCKET)}"
: "${S3_BUCKET:?.env에 S3_BUCKET}"
REGION="${AWS_REGION:-ap-northeast-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
DESIRED="${DESIRED:-2}"; AS_MIN="${AS_MIN:-2}"; AS_MAX="${AS_MAX:-6}"; CPU_TARGET="${CPU_TARGET:-50}"
MAX_QUEUE="${MAX_QUEUE:-4}"; WAF_MODE="${WAF_MODE:-block}"; WAF_RATE_LIMIT="${WAF_RATE_LIMIT:-300}"
# (MAX_QUEUE+1) × 최악 추론 8초 + 최악 저장 18초 ≤ ALB 유휴 60초 (#30, #32 6번) → 1~4만. 넘으면 끝 요청이 503이 아니라 504
if ! [[ "$MAX_QUEUE" =~ ^[0-9]+$ ]] || (( MAX_QUEUE < 1 || (MAX_QUEUE + 1) * 8 + 18 > 60 )); then
  echo "MAX_QUEUE=${MAX_QUEUE}는 쓸 수 없습니다: (N+1)×8+18 ≤ 60초가 되도록 1~4 (#32)"; exit 1
fi
NAME=garim; CLUSTER=garim; SERVICE=garim; TG=garim-tg; ALB=garim-alb; WAF=garim-waf
LOG_GROUP=/ecs/garim; API_KEY_PARAM=/garim/api-key; PORT=8000

say() { printf '\n== %s\n' "$*"; }
# 만드는·바꾸는 명령은 run으로. DRY_RUN=1이면 출력만 하고 PLACEHOLDER를 돌려준다
run() {
  if [ "$DRY" = "1" ]; then
    printf '  [DRY] aws %s\n' "$(printf '%q ' "$@" | sed -E 's/[0-9]{12}/<account>/g' | cut -c1-220)" >&2
    echo "DRY-PLACEHOLDER"
  else
    aws "$@"
  fi
}
mask() { sed -E 's/[0-9]{12}/<account>/g'; }
# 중간에 멈추면(예: services-stable 10분 초과) 이미 만든 ALB·Task가 켜진 채 남는다 → 끄는 방법을 알려 준다
if [ "$DRY" != "1" ]; then
  trap 'echo; echo "!! 중간에 멈췄습니다. 이미 만든 ALB·WAF·Task가 켜져 있을 수 있습니다 (시간당 요금)."; echo "   원인 확인 후 끄기: AWS_PROFILE=garim bash scripts/aws-deploy-down.sh --yes"' ERR
fi

say "확인"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
aws sts get-caller-identity --query Arn --output text | mask
[ "$DRY" = "1" ] && echo "DRY_RUN: 아무것도 만들지 않습니다"
VPC=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)
# 가용 영역 2곳(a, c) 기본 서브넷
SUBNETS=$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" "Name=default-for-az,Values=true" \
  "Name=availability-zone,Values=${REGION}a,${REGION}c" --query 'Subnets[].SubnetId' --output text)
[ "$(wc -w <<< "$SUBNETS")" -eq 2 ] || { echo "서브넷 2개를 못 찾음: $SUBNETS"; exit 1; }
SUBNET_CSV=$(tr '\t ' ',,' <<< "$SUBNETS")
sg() { aws ec2 describe-security-groups --filters "Name=vpc-id,Values=$VPC" "Name=group-name,Values=$1" --query 'SecurityGroups[0].GroupId' --output text; }
ALB_SG=$(sg garim-alb-sg); TASK_SG=$(sg garim-task-sg)
[ "$ALB_SG" != "None" ] && [ "$TASK_SG" != "None" ] || { echo "보안 그룹이 없음 → scripts/aws-deploy-base.sh 먼저"; exit 1; }
[ "$(aws ecs describe-clusters --clusters $CLUSTER --query 'clusters[0].status' --output text)" = "ACTIVE" ] || { echo "클러스터 없음 → aws-deploy-base.sh"; exit 1; }
DIGEST=$(aws ecr describe-images --repository-name garim --image-ids imageTag="$TAG" --query 'imageDetails[0].imageDigest' --output text)
IMAGE="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/garim@$DIGEST"   # 태그가 아니라 digest로 고정 (verify_release taskdef 검사)
echo "이미지: garim:$TAG → garim@${DIGEST:0:19}…"
echo "서브넷: 2개 (${REGION}a, ${REGION}c) · Task ${DESIRED}개 · 자동 확장 $AS_MIN~$AS_MAX (CPU $CPU_TARGET%) · MAX_QUEUE $MAX_QUEUE · WAF $WAF_MODE $WAF_RATE_LIMIT/5분"

say "대상 그룹: $TG"
TG_ARN=$(aws elbv2 describe-target-groups --names $TG --query 'TargetGroups[0].TargetGroupArn' --output text 2>/dev/null || echo None)
if [ "$TG_ARN" = "None" ]; then
  TG_ARN=$(run elbv2 create-target-group --name $TG --protocol HTTP --port $PORT --target-type ip --vpc-id "$VPC" \
    --health-check-protocol HTTP --health-check-path /health --health-check-interval-seconds 10 \
    --health-check-timeout-seconds 5 --healthy-threshold-count 2 --unhealthy-threshold-count 3 --matcher HttpCode=200 \
    --tags Key=Project,Value=garim --query 'TargetGroups[0].TargetGroupArn' --output text)
  echo "생성 (ip 대상, /health 10초 간격, healthy 2)"
else echo "이미 있음"; fi
# 길이가 0.13~8초로 다른 요청을 놀고 있는 Task로 (#29 2절), 등록 취소 지연 60초 (#32 7번)
run elbv2 modify-target-group-attributes --target-group-arn "$TG_ARN" --attributes \
  Key=load_balancing.algorithm.type,Value=least_outstanding_requests Key=deregistration_delay.timeout_seconds,Value=60 >/dev/null

say "ALB: $ALB"
ALB_ARN=$(aws elbv2 describe-load-balancers --names $ALB --query 'LoadBalancers[0].LoadBalancerArn' --output text 2>/dev/null || echo None)
if [ "$ALB_ARN" = "None" ]; then
  # shellcheck disable=SC2086
  ALB_ARN=$(run elbv2 create-load-balancer --name $ALB --type application --scheme internet-facing --ip-address-type ipv4 \
    --subnets $SUBNETS --security-groups "$ALB_SG" --tags Key=Project,Value=garim \
    --query 'LoadBalancers[0].LoadBalancerArn' --output text)
  echo "생성 (요금 시작). 사용 가능해질 때까지 대기…"
  [ "$DRY" = "1" ] || aws elbv2 wait load-balancer-available --load-balancer-arns "$ALB_ARN"
else echo "이미 있음"; fi
run elbv2 modify-load-balancer-attributes --load-balancer-arn "$ALB_ARN" --attributes Key=idle_timeout.timeout_seconds,Value=60 >/dev/null
L=$( [ "$DRY" = "1" ] && echo None || aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --query 'Listeners[?Port==`80`].ListenerArn | [0]' --output text)
if [ "$L" = "None" ]; then
  run elbv2 create-listener --load-balancer-arn "$ALB_ARN" --protocol HTTP --port 80 \
    --default-actions "Type=forward,TargetGroupArn=$TG_ARN" --tags Key=Project,Value=garim >/dev/null
  echo "리스너 HTTP 80 → $TG"
fi

say "WAF: $WAF ($WAF_MODE, IP당 5분 ${WAF_RATE_LIMIT}건)"
ACTION=$( [ "$WAF_MODE" = "count" ] && echo '{"Count":{}}' || echo '{"Block":{}}' )
RULES=$(cat <<JSON
[{"Name":"rate-per-ip","Priority":0,
  "Statement":{"RateBasedStatement":{"Limit":$WAF_RATE_LIMIT,"EvaluationWindowSec":300,"AggregateKeyType":"IP"}},
  "Action":$ACTION,
  "VisibilityConfig":{"SampledRequestsEnabled":true,"CloudWatchMetricsEnabled":true,"MetricName":"garim-rate-per-ip"}}]
JSON
)
VIS='SampledRequestsEnabled=true,CloudWatchMetricsEnabled=true,MetricName=garim-waf'
WAF_ID=$(aws wafv2 list-web-acls --scope REGIONAL --query "WebACLs[?Name=='$WAF'].Id | [0]" --output text)
if [ "$WAF_ID" = "None" ]; then
  WAF_ARN=$(run wafv2 create-web-acl --name $WAF --scope REGIONAL --default-action Allow={} --rules "$RULES" \
    --visibility-config "$VIS" --tags Key=Project,Value=garim --query 'Summary.ARN' --output text)
  echo "생성"
else
  LOCK=$(aws wafv2 get-web-acl --name $WAF --scope REGIONAL --id "$WAF_ID" --query LockToken --output text)
  run wafv2 update-web-acl --name $WAF --scope REGIONAL --id "$WAF_ID" --lock-token "$LOCK" --default-action Allow={} \
    --rules "$RULES" --visibility-config "$VIS" >/dev/null
  WAF_ARN=$(aws wafv2 get-web-acl --name $WAF --scope REGIONAL --id "$WAF_ID" --query 'WebACL.ARN' --output text)
  echo "이미 있음 → 규칙 갱신"
fi
CUR=$( [ "$DRY" = "1" ] && echo None || aws wafv2 get-web-acl-for-resource --resource-arn "$ALB_ARN" --query 'WebACL.Name' --output text 2>/dev/null || echo None)
if [ "$CUR" != "$WAF" ]; then
  # 새 ALB·Web ACL은 바로 연결이 안 될 때가 있어 몇 번 다시 시도
  for i in 1 2 3 4 5 6; do run wafv2 associate-web-acl --web-acl-arn "$WAF_ARN" --resource-arn "$ALB_ARN" >/dev/null 2>&1 && break; sleep 10; done
  # 다시 시도가 전부 실패했을 수 있으니 실제 연결 상태로 확인 (#42 리뷰: 안 붙었는데 "연결"로 나오면 IP당 제한 없이 열림)
  if [ "$DRY" != "1" ]; then
    CUR=$(aws wafv2 get-web-acl-for-resource --resource-arn "$ALB_ARN" --query 'WebACL.Name' --output text 2>/dev/null || echo None)
    [ "$CUR" = "$WAF" ] || { echo "WAF가 ALB에 연결되지 않았습니다 (현재: $CUR)"; false; }
  fi
  if [ "$DRY" = "1" ]; then echo "ALB에 연결 (DRY: 연결 확인은 실제 실행 때)"; else echo "ALB에 연결 (확인됨)"; fi
fi

say "Task Definition: $NAME"
TD_JSON=$(python3 - "$ACCOUNT" "$REGION" "$IMAGE" "$S3_BUCKET" "$MAX_QUEUE" "$LOG_GROUP" "$API_KEY_PARAM" "$PORT" <<'PY'
import json, sys
acct, region, image, bucket, max_queue, log_group, key_param, port = sys.argv[1:]
health = "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)\""
print(json.dumps({
  "family": "garim", "networkMode": "awsvpc", "requiresCompatibilities": ["FARGATE"],
  "cpu": "1024", "memory": "2048",
  "runtimePlatform": {"cpuArchitecture": "X86_64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": f"arn:aws:iam::{acct}:role/garim-task-execution-role",
  "taskRoleArn": f"arn:aws:iam::{acct}:role/garim-task-role",
  "containerDefinitions": [{
    "name": "garim", "image": image, "essential": True,
    "portMappings": [{"containerPort": int(port), "protocol": "tcp"}],
    "environment": [{"name": k, "value": v} for k, v in [
      ("MODEL_VERSION", "v1"), ("S3_BUCKET", bucket), ("DDB_TABLE", "garim-requests"),
      ("AWS_REGION", region), ("MAX_QUEUE", max_queue)]],
    "secrets": [{"name": "API_KEY", "valueFrom": f"arn:aws:ssm:{region}:{acct}:parameter{key_param}"}],
    "linuxParameters": {"initProcessEnabled": True},
    "healthCheck": {"command": ["CMD-SHELL", health], "interval": 30, "timeout": 5, "retries": 3, "startPeriod": 60},
    "stopTimeout": 120,
    "logConfiguration": {"logDriver": "awslogs", "options": {
      "awslogs-group": log_group, "awslogs-region": region, "awslogs-stream-prefix": "garim"}},
  }],
  "tags": [{"key": "Project", "value": "garim"}],
}))
PY
)
TD_ARN=$(run ecs register-task-definition --cli-input-json "$TD_JSON" --query 'taskDefinition.taskDefinitionArn' --output text)
TD_REV=${TD_ARN##*:}
echo "등록: $NAME:$TD_REV (1 vCPU · 2GB, digest 고정, API_KEY는 SSM, MAX_QUEUE=$MAX_QUEUE)"

say "ECS Service: $SERVICE"
STATUS=$(aws ecs describe-services --cluster $CLUSTER --services $SERVICE --query 'services[0].status' --output text 2>/dev/null || echo None)
if [ "$STATUS" = "ACTIVE" ]; then
  run ecs update-service --cluster $CLUSTER --service $SERVICE --task-definition "$TD_ARN" --desired-count "$DESIRED" >/dev/null
  echo "이미 있음 → $NAME:${TD_REV}로 갱신, Task ${DESIRED}개"
else
  run ecs create-service --cluster $CLUSTER --service-name $SERVICE --task-definition "$TD_ARN" \
    --desired-count "$DESIRED" --launch-type FARGATE --platform-version LATEST \
    --network-configuration "awsvpcConfiguration={subnets=[$SUBNET_CSV],securityGroups=[$TASK_SG],assignPublicIp=ENABLED}" \
    --load-balancers "targetGroupArn=$TG_ARN,containerName=garim,containerPort=$PORT" \
    --health-check-grace-period-seconds 120 \
    --deployment-configuration "deploymentCircuitBreaker={enable=true,rollback=true},maximumPercent=200,minimumHealthyPercent=100" \
    --propagate-tags SERVICE --tags key=Project,value=garim >/dev/null
  echo "생성 (가용 영역 2곳, 서킷 브레이커·자동 롤백, 헬스 체크 유예 120초)"
fi

say "자동 확장: $AS_MIN~$AS_MAX, CPU $CPU_TARGET%"
RID="service/$CLUSTER/$SERVICE"
run application-autoscaling register-scalable-target --service-namespace ecs --scalable-dimension ecs:service:DesiredCount \
  --resource-id "$RID" --min-capacity "$AS_MIN" --max-capacity "$AS_MAX" >/dev/null
run application-autoscaling put-scaling-policy --service-namespace ecs --scalable-dimension ecs:service:DesiredCount \
  --resource-id "$RID" --policy-name garim-cpu --policy-type TargetTrackingScaling \
  --target-tracking-scaling-policy-configuration "{\"TargetValue\":$CPU_TARGET,\"PredefinedMetricSpecification\":{\"PredefinedMetricType\":\"ECSServiceAverageCPUUtilization\"},\"ScaleOutCooldown\":60,\"ScaleInCooldown\":300}" >/dev/null
echo "설정"

if [ "$DRY" = "1" ]; then say "DRY_RUN 끝 (아무것도 안 만듦, 실제로 켜면 끝에 aws-monitoring.sh로 대시보드·알람 갱신)"; exit 0; fi

say "Service 안정화 대기 (이미지 받기 + 모델 적재, 몇 분)"
aws ecs wait services-stable --cluster $CLUSTER --services $SERVICE && echo "안정화"
DNS=$(aws elbv2 describe-load-balancers --load-balancer-arns "$ALB_ARN" --query 'LoadBalancers[0].DNSName' --output text)
say "켜짐"
echo "ALB 주소: http://$DNS   (허용 IP에서만 접속, 공유 시 레포·카톡에 올리지 않기)"
curl -s --max-time 5 "http://$DNS/health" || echo "(/health 응답 없음: 이 PC IP가 ALLOWED_CIDRS에 있는지 확인)"
echo
# ALB·대상 그룹 차원이 켤 때마다 바뀌어서 대시보드·알람을 새 ALB 기준으로 다시 만든다 (#17)
say "모니터링 갱신"
if ! bash scripts/aws-monitoring.sh; then
  echo "!! 모니터링 갱신 실패 (서비스는 켜져 있음). 다시: AWS_PROFILE=garim bash scripts/aws-monitoring.sh"
fi
echo
echo "다음:"
echo "  AWS_PROFILE=garim python scripts/release_manifest.py --tag $TAG --task-def $NAME:$TD_REV"
echo "  AWS_PROFILE=garim python scripts/verify_release.py releases/$TAG.json --health-url http://$DNS --write"
echo "  UI: 저장소 루트 .env의 GARIM_API_URL=http://$DNS (ui/.env는 만들지 않기: 있으면 루트 .env를 안 읽음)"
echo "  끝나면: AWS_PROFILE=garim bash scripts/aws-deploy-down.sh --yes"
