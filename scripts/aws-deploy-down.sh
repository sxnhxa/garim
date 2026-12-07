#!/usr/bin/env bash
# GARIM 끄기 (#16, #32): 시간당 요금이 나가는 것만 지웁니다.
#
#   지움   : 자동 확장 → ECS Service(Task) → 리스너 → ALB → 대상 그룹 → WAF
#   남김   : 보안 그룹 · 클러스터 · ECR 이미지 · SSM API 키 · Task Definition · 로그 · S3 · DynamoDB ·
#            대시보드 · 로그 지표 필터 · SNS 주제 (모두 무료 또는 사용량 과금). 알람은 지움(ALB를 가리켜서)
#   발표 후 전체 정리는 #20 (이 스크립트 + 남긴 것까지)
#
# 사용:
#   AWS_PROFILE=garim DRY_RUN=1 bash scripts/aws-deploy-down.sh   # 지울 것만 출력
#   AWS_PROFILE=garim bash scripts/aws-deploy-down.sh --yes       # 실제로 끔
set -euo pipefail
cd "$(dirname "$0")/.."

DRY="${DRY_RUN:-0}"
if [ "$DRY" != "1" ] && [ "${1:-}" != "--yes" ]; then
  echo "실제로 끄려면 --yes를 붙이세요. 미리 보기는 DRY_RUN=1"; exit 1
fi
REGION="${AWS_REGION:-ap-northeast-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
CLUSTER=garim; SERVICE=garim; TG=garim-tg; ALB=garim-alb; WAF=garim-waf

say() { printf '\n== %s\n' "$*"; }
LEFT=()   # 다시 시도 후에도 남은 자원 (#42 리뷰: 실패해도 "삭제"로 나오면 요금이 계속 나감)
run() {
  if [ "$DRY" = "1" ]; then printf '  [DRY] aws %s\n' "$(printf '%q ' "$@" | sed -E 's/[0-9]{12}/<account>/g' | cut -c1-200)"
  else aws "$@"; fi
}

say "확인"
aws sts get-caller-identity --query Arn --output text | sed -E 's/[0-9]{12}/<account>/'
[ "$DRY" = "1" ] && echo "DRY_RUN: 아무것도 지우지 않습니다"

ALB_ARN=$(aws elbv2 describe-load-balancers --names $ALB --query 'LoadBalancers[0].LoadBalancerArn' --output text 2>/dev/null || echo None)
if [ "$ALB_ARN" != "None" ]; then
  CREATED=$(aws elbv2 describe-load-balancers --load-balancer-arns "$ALB_ARN" --query 'LoadBalancers[0].CreatedTime' --output text)
  python3 - "$CREATED" <<'PY'
import sys
from datetime import datetime, timezone
c = datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
h = (datetime.now(timezone.utc) - c).total_seconds() / 3600
print(f"ALB가 켜져 있던 시간: {h:.1f}시간 → ALB+WAF 약 ${h * 0.043:.2f} (Task 비용은 별도, docs/cost-estimate.md)")
PY
fi

say "알람 삭제 (대시보드는 마지막 그래프를 보여 주게 남김)"
# 알람은 지워진 ALB를 가리키게 되므로 지운다. 실패해도 요금과 무관해서 끄기는 계속
bash scripts/aws-monitoring.sh --delete-alarms | LC_ALL=C sed -nE '/^(삭제|없음)/p' || echo "알람 삭제 실패 (요금 영향 없음): bash scripts/aws-monitoring.sh --delete-alarms"

say "자동 확장 해제"
if aws application-autoscaling describe-scalable-targets --service-namespace ecs \
     --resource-ids "service/$CLUSTER/$SERVICE" --query 'length(ScalableTargets)' --output text | grep -qx 1; then
  # 등록을 풀면 정책과 정책이 만든 CloudWatch 알람도 같이 지워진다
  run application-autoscaling deregister-scalable-target --service-namespace ecs \
    --scalable-dimension ecs:service:DesiredCount --resource-id "service/$CLUSTER/$SERVICE"
  echo "해제"
else echo "없음"; fi

say "ECS Service: $SERVICE"
STATUS=$(aws ecs describe-services --cluster $CLUSTER --services $SERVICE --query 'services[0].status' --output text 2>/dev/null || echo None)
if [ "$STATUS" = "ACTIVE" ]; then
  run ecs update-service --cluster $CLUSTER --service $SERVICE --desired-count 0 >/dev/null
  run ecs delete-service --cluster $CLUSTER --service $SERVICE --force >/dev/null
  echo "Task 0개 → 삭제 요청"
  [ "$DRY" = "1" ] || { aws ecs wait services-inactive --cluster $CLUSTER --services $SERVICE && echo "삭제됨"; }
else echo "없음 ($STATUS)"; fi

say "ALB: $ALB"
if [ "$ALB_ARN" != "None" ]; then
  for L in $(aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --query 'Listeners[].ListenerArn' --output text); do
    run elbv2 delete-listener --listener-arn "$L"
  done
  run elbv2 delete-load-balancer --load-balancer-arn "$ALB_ARN"
  echo "삭제 요청 (요금 멈춤)"
  [ "$DRY" = "1" ] || { aws elbv2 wait load-balancers-deleted --load-balancer-arns "$ALB_ARN" && echo "삭제됨"; }
else echo "없음"; fi

say "대상 그룹: $TG"
TG_ARN=$(aws elbv2 describe-target-groups --names $TG --query 'TargetGroups[0].TargetGroupArn' --output text 2>/dev/null || echo None)
if [ "$TG_ARN" != "None" ]; then
  # ALB가 완전히 지워져야 지울 수 있음
  for i in 1 2 3 4 5 6; do run elbv2 delete-target-group --target-group-arn "$TG_ARN" 2>/dev/null && break; sleep 10; done
  if [ "$DRY" != "1" ] && [ "$(aws elbv2 describe-target-groups --names $TG --query 'length(TargetGroups)' --output text 2>/dev/null || echo 0)" != "0" ]; then
    echo "!! 삭제 실패: 아직 남아 있음"; LEFT+=("대상 그룹 $TG")
  else echo "삭제"; fi
else echo "없음"; fi

say "WAF: $WAF"
WAF_ID=$(aws wafv2 list-web-acls --scope REGIONAL --query "WebACLs[?Name=='$WAF'].Id | [0]" --output text)
if [ "$WAF_ID" != "None" ]; then
  # ALB를 지우면 연결은 자동으로 풀린다. 연결이 남아 있으면 삭제가 거절돼서 몇 번 다시 시도
  for i in 1 2 3 4 5 6; do
    LOCK=$(aws wafv2 get-web-acl --name $WAF --scope REGIONAL --id "$WAF_ID" --query LockToken --output text)
    run wafv2 delete-web-acl --name $WAF --scope REGIONAL --id "$WAF_ID" --lock-token "$LOCK" 2>/dev/null && break
    sleep 10
  done
  if [ "$DRY" != "1" ] && [ "$(aws wafv2 list-web-acls --scope REGIONAL --query "WebACLs[?Name=='$WAF'].Id | [0]" --output text)" != "None" ]; then
    echo "!! 삭제 실패: 아직 남아 있음 (Web ACL 월 요금 계속)"; LEFT+=("WAF $WAF")
  else echo "삭제"; fi
else echo "없음"; fi

if [ "${#LEFT[@]}" -gt 0 ]; then
  say "덜 꺼짐"
  printf '  남은 것: %s\n' "${LEFT[@]}"
  echo "  잠시 뒤 다시 실행하거나 콘솔에서 확인: AWS_PROFILE=garim bash scripts/aws-deploy-down.sh --yes"
  exit 1
fi
say "꺼짐"
echo "남은 것(무료·사용량 과금): 보안 그룹, 클러스터, ECR 이미지, SSM 키, Task Definition, 로그, S3, DynamoDB, 대시보드·지표 필터·SNS"
echo "다시 켜기: AWS_PROFILE=garim bash scripts/aws-deploy-up.sh <태그> --yes  (ALB 주소가 바뀜 → UI .env 갱신)"
