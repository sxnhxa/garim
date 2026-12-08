#!/usr/bin/env bash
# 부하 · 장애 테스트 동안 15초마다 Task 수와 대상 그룹 상태를 기록 (조회만)
export AWS_PROFILE=garim AWS_REGION=ap-northeast-2 AWS_PAGER=""
OUT="$1"; SECS="${2:-900}"; GAP="${3:-15}"
TG=$(aws elbv2 describe-target-groups --names garim-tg --query 'TargetGroups[0].TargetGroupArn' --output text)
echo "kst,desired,running,pending,healthy,other_targets" > "$OUT"
end=$(( $(date +%s) + SECS ))
while [ "$(date +%s)" -lt "$end" ]; do
  read -r d r p < <(aws ecs describe-services --cluster garim --services garim --query 'services[0].[desiredCount,runningCount,pendingCount]' --output text)
  states=$(aws elbv2 describe-target-health --target-group-arn "$TG" --query 'TargetHealthDescriptions[].TargetHealth.State' --output text | tr '\t' '\n')
  h=$(grep -c '^healthy$' <<< "$states"); o=$(grep -v '^healthy$' <<< "$states" | grep -v '^$' | sort | uniq -c | awk '{printf "%s:%s ", $2, $1}')
  echo "$(TZ=Asia/Seoul date +%H:%M:%S),$d,$r,$p,$h,$o" >> "$OUT"
  sleep "$GAP"
done
