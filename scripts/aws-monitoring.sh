#!/usr/bin/env bash
# GARIM 모니터링 (#17, docs/cloud-ops-plan.md "운영"): 로그 지표 필터 · SNS 알림 · 대시보드 · 알람
#
#   항상        로그 지표 필터 4개 (/ecs/garim → 네임스페이스 GARIM)
#                 SuccessCount  status = "SUCCESS"
#                 ErrorCount    status = "FAILED"  (401·422도 셈 → 알람에는 안 씀)
#                 BusyCount     error_code = "SERVER_BUSY"  (과부하 거절, 부하 테스트 증빙)
#                 LatencyMs     성공 요청의 latency_ms (1ms짜리 503이 섞여 p95가 낮게 보이지 않게)
#               SNS 주제 garim-alerts (+ .env의 ALERT_EMAIL 이메일 구독. 주소는 레포에 적지 않음)
#   ALB 있을 때 대시보드 garim 전체 + 알람 2개
#                 garim-5xx-rate      (대상 5xx + ALB 5xx) / 요청 수 > ALARM_5XX_PCT %  (1분 단위, 3번 중 2번)
#                 garim-p95-latency   TargetResponseTime p95 > ALARM_P95_SEC 초          (1분 단위, 3번 중 2번)
#               ALB·대상 그룹은 켤 때마다 새로 생겨서 차원 값이 바뀜 → 켜기 스크립트가 끝에서 이 스크립트를 다시 부름
#   ALB 없을 때 대시보드는 로그 지표 · ECS · WAF만, 알람은 만들지 않음
#   --delete-alarms  알람만 지움 (끄기 스크립트가 부름). 대시보드는 마지막으로 켰을 때 그래프를 그대로 보여 줘서
#                    끈 뒤에도 증빙 캡처 가능. 필터·SNS·대시보드는 #20에서 정리
#
# 사용:
#   AWS_PROFILE=garim DRY_RUN=1 bash scripts/aws-monitoring.sh   # 만들 것만 출력
#   AWS_PROFILE=garim bash scripts/aws-monitoring.sh
# 환경 변수: ALARM_5XX_PCT=5  ALARM_P95_SEC=10  (잠정값. 부하 테스트를 보고 확정, #32)
# 요금: 사용자 지정 지표 4개, 알람 지표 4개, 대시보드 1개 → 프리 티어(지표 10 · 알람 10 · 대시보드 3) 안
set -euo pipefail
cd "$(dirname "$0")/.."

# .env에서는 이 스크립트가 쓰는 값만 읽는다(#42 리뷰). 명령줄 환경 변수가 우선
env_get() {
  [ -f .env ] || return 0
  LC_ALL=C sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" .env | tail -1 | tr -d '\r' \
    | LC_ALL=C sed -E "s/^[[:space:]]*['\"]?//; s/['\"]?[[:space:]]*$//"
}
ALERT_EMAIL="${ALERT_EMAIL:-$(env_get ALERT_EMAIL)}"
REGION="${AWS_REGION:-ap-northeast-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
DRY="${DRY_RUN:-0}"
ALARM_5XX_PCT="${ALARM_5XX_PCT:-5}"; ALARM_P95_SEC="${ALARM_P95_SEC:-10}"
LOG_GROUP=/ecs/garim; NS=GARIM; TOPIC=garim-alerts; DASH=garim
CLUSTER=garim; SERVICE=garim; ALB=garim-alb; TG=garim-tg; WAF=garim-waf
ALARMS=(garim-5xx-rate garim-p95-latency)

say() { printf '\n== %s\n' "$*"; }
run() {
  if [ "$DRY" = "1" ]; then
    printf '  [DRY] aws %s\n' "$(printf '%q ' "$@" | sed -E 's/[0-9]{12}/<account>/g' | cut -c1-200)" >&2
    echo "DRY-PLACEHOLDER"
  else
    aws "$@"
  fi
}

say "확인"
aws sts get-caller-identity --query Arn --output text | sed -E 's/[0-9]{12}/<account>/'
[ "$DRY" = "1" ] && echo "DRY_RUN: 아무것도 만들지 않습니다"

if [ "${1:-}" = "--delete-alarms" ]; then
  say "알람 삭제: ${ALARMS[*]}"
  EXIST=$(aws cloudwatch describe-alarms --alarm-names "${ALARMS[@]}" --query 'MetricAlarms[].AlarmName' --output text)
  if [ -n "$EXIST" ]; then
    # shellcheck disable=SC2086
    run cloudwatch delete-alarms --alarm-names $EXIST >/dev/null
    echo "삭제: $EXIST"
  else echo "없음"; fi
  exit 0
fi

say "로그 지표 필터: $LOG_GROUP → $NS"
put_filter() {  # 이름 패턴 지표 값 단위
  run logs put-metric-filter --log-group-name "$LOG_GROUP" --filter-name "$1" --filter-pattern "$2" \
    --metric-transformations "metricName=$3,metricNamespace=$NS,metricValue=$4,unit=$5" >/dev/null
  echo "  $1 → $3"
}
put_filter garim-success '{ $.status = "SUCCESS" }' SuccessCount 1 Count
put_filter garim-error '{ $.status = "FAILED" }' ErrorCount 1 Count
put_filter garim-busy '{ $.error_code = "SERVER_BUSY" }' BusyCount 1 Count
put_filter garim-latency '{ $.status = "SUCCESS" && $.latency_ms >= 0 }' LatencyMs '$.latency_ms' Milliseconds

say "SNS: $TOPIC"
TOPIC_ARN=$(run sns create-topic --name $TOPIC --tags Key=Project,Value=garim --query TopicArn --output text)   # 있으면 그대로 돌려줌
echo "주제 준비"
if [ -n "$ALERT_EMAIL" ]; then
  # 주소는 화면에 찍지 않는다
  SUBS=$( [ "$DRY" = "1" ] && echo 0 || aws sns list-subscriptions-by-topic --topic-arn "$TOPIC_ARN" \
    --query "length(Subscriptions[?Endpoint=='$ALERT_EMAIL'])" --output text)
  if [ "$SUBS" = "0" ]; then
    run sns subscribe --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$ALERT_EMAIL" >/dev/null
    echo "이메일 구독 요청 → 받은 메일의 Confirm subscription을 눌러야 알림이 옵니다"
  else echo "이메일 구독 이미 있음"; fi
else
  echo "ALERT_EMAIL이 없어 구독은 건너뜀 (.env에 ALERT_EMAIL=… 넣고 다시 실행)"
fi

say "ALB 확인"
ALB_ARN=$(aws elbv2 describe-load-balancers --names $ALB --query 'LoadBalancers[0].LoadBalancerArn' --output text 2>/dev/null || echo None)
TG_ARN=$(aws elbv2 describe-target-groups --names $TG --query 'TargetGroups[0].TargetGroupArn' --output text 2>/dev/null || echo None)
if [ "$ALB_ARN" != "None" ] && [ "$TG_ARN" != "None" ]; then
  LB_DIM=${ALB_ARN#*:loadbalancer/}   # app/garim-alb/…
  TG_DIM=${TG_ARN##*:}                # targetgroup/garim-tg/…
  echo "켜져 있음 → 대시보드 전체 + 알람"
else
  LB_DIM=""; TG_DIM=""
  echo "꺼져 있음 → 대시보드는 로그 지표·ECS·WAF만, 알람 없음"
fi

if [ -n "$LB_DIM" ]; then
  say "알람 (5xx > ${ALARM_5XX_PCT}%, p95 > ${ALARM_P95_SEC}초, 잠정값)"
  M5=$(python3 - "$LB_DIM" <<'PY'
import json, sys
lb = [{"Name": "LoadBalancer", "Value": sys.argv[1]}]
def m(i, name):
    return {"Id": i, "ReturnData": False, "MetricStat": {"Metric": {"Namespace": "AWS/ApplicationELB",
            "MetricName": name, "Dimensions": lb}, "Period": 60, "Stat": "Sum"}}
print(json.dumps([m("req", "RequestCount"), m("t5", "HTTPCode_Target_5XX_Count"), m("e5", "HTTPCode_ELB_5XX_Count"),
    {"Id": "rate", "Label": "5xx 비율(%)", "ReturnData": True,
     "Expression": "IF(req > 0, 100 * (FILL(t5, 0) + FILL(e5, 0)) / req, 0)"}]))
PY
)
  run cloudwatch put-metric-alarm --alarm-name garim-5xx-rate \
    --alarm-description "GARIM 5xx 비율 (대상 5xx + ALB 5xx) / 요청 수. SERVER_BUSY 503도 포함 (#17)" \
    --metrics "$M5" --comparison-operator GreaterThanThreshold --threshold "$ALARM_5XX_PCT" \
    --evaluation-periods 3 --datapoints-to-alarm 2 --treat-missing-data notBreaching \
    --alarm-actions "$TOPIC_ARN" --ok-actions "$TOPIC_ARN" --tags Key=Project,Value=garim >/dev/null
  echo "  garim-5xx-rate"
  run cloudwatch put-metric-alarm --alarm-name garim-p95-latency \
    --alarm-description "GARIM ALB TargetResponseTime p95 (#17)" \
    --namespace AWS/ApplicationELB --metric-name TargetResponseTime --dimensions "Name=LoadBalancer,Value=$LB_DIM" \
    --extended-statistic p95 --period 60 --comparison-operator GreaterThanThreshold --threshold "$ALARM_P95_SEC" \
    --evaluation-periods 3 --datapoints-to-alarm 2 --treat-missing-data notBreaching \
    --alarm-actions "$TOPIC_ARN" --ok-actions "$TOPIC_ARN" --tags Key=Project,Value=garim >/dev/null
  echo "  garim-p95-latency"
fi

say "대시보드: $DASH"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BODY=$(python3 - "$REGION" "$ACCOUNT" "$LB_DIM" "$TG_DIM" "$ALARM_5XX_PCT" "$ALARM_P95_SEC" <<'PY'
import json, sys
region, account, lb, tg, pct, p95 = sys.argv[1:]
W = []
def add(title, metrics, w=12, h=6, stat="Sum", **props):
    W.append({"type": "metric", "width": w, "height": h, "properties": {
        "title": title, "region": region, "view": "timeSeries", "stacked": False, "period": 60, "stat": stat,
        "metrics": metrics, **props}})
def text(md, h=2):
    W.append({"type": "text", "width": 24, "height": h, "properties": {"markdown": md}})

text("## GARIM 운영 대시보드 (#17)\n1분 단위. ALB 그래프는 마지막으로 켠 ALB 기준이고, 켤 때마다 켜기 스크립트가 다시 만듭니다. "
     "알람 임계값은 잠정값입니다 (5xx 비율 > " + pct + "%, p95 > " + p95 + "초)." +
     ("" if lb else "\n\n**지금 ALB가 꺼져 있어 ALB 그래프와 알람이 없습니다.**"))
if lb:
    L = ["LoadBalancer", lb]
    add("요청 수 (ALB)", [["AWS/ApplicationELB", "RequestCount", *L, {"label": "요청"}]])
    add("응답 시간 (ALB, 초)", [["AWS/ApplicationELB", "TargetResponseTime", *L, {"stat": "p50", "label": "p50"}],
                              ["...", {"stat": "p95", "label": "p95"}]], stat="p95",
        annotations={"horizontal": [{"label": "알람 p95", "value": float(p95)}]})
    add("5xx (ALB)", [["AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", *L, {"label": "대상 5xx (SERVER_BUSY 포함)"}],
                      [".", "HTTPCode_ELB_5XX_Count", ".", ".", {"label": "ALB 5xx (502·503·504)"}]])
    add("정상 Task 수 (대상 그룹)", [["AWS/ApplicationELB", "HealthyHostCount", "TargetGroup", tg, *L, {"label": "정상"}],
                                 [".", "UnHealthyHostCount", ".", ".", ".", ".", {"label": "비정상"}]], stat="Maximum")
add("ECS CPU · 메모리 (%)", [["AWS/ECS", "CPUUtilization", "ClusterName", "garim", "ServiceName", "garim", {"label": "CPU"}],
                           [".", "MemoryUtilization", ".", ".", ".", ".", {"label": "메모리"}]], stat="Average",
    annotations={"horizontal": [{"label": "자동 확장 목표 50%", "value": 50}]}, yAxis={"left": {"min": 0, "max": 100}})
add("요청 결과 (로그)", [["GARIM", "SuccessCount", {"label": "성공"}], [".", "ErrorCount", {"label": "실패(401·422·503 등)"}],
                       [".", "BusyCount", {"label": "SERVER_BUSY"}]])
add("처리 시간 (로그, 성공 요청, ms)", [["GARIM", "LatencyMs", {"stat": "p50", "label": "p50"}],
                                   ["...", {"stat": "p95", "label": "p95"}]], stat="p95")
add("WAF IP당 요청 제한", [["AWS/WAFV2", "BlockedRequests", "WebACL", "garim-waf", "Region", region, "Rule", "garim-rate-per-ip", {"label": "차단(403)"}],
                         [".", "CountedRequests", ".", ".", ".", ".", ".", ".", {"label": "셈만(count 모드)"}]])
if lb:
    W.append({"type": "alarm", "width": 24, "height": 2, "properties": {"title": "알람", "alarms": [
        f"arn:aws:cloudwatch:{region}:{account}:alarm:garim-5xx-rate",
        f"arn:aws:cloudwatch:{region}:{account}:alarm:garim-p95-latency"]}})
print(json.dumps({"widgets": W}))
PY
)
OUT=$(run cloudwatch put-dashboard --dashboard-name $DASH --dashboard-body "$BODY" --query 'DashboardValidationMessages' --output text)
[ -z "$OUT" ] || [ "$OUT" = "None" ] || [ "$OUT" = "DRY-PLACEHOLDER" ] || { echo "대시보드 검증 메시지: $OUT"; exit 1; }
echo "저장 (위젯 $(python3 -c 'import json,sys; print(len(json.loads(sys.argv[1])["widgets"]))' "$BODY")개)"
echo "보기: CloudWatch 콘솔 → 대시보드 → $DASH (서울 리전)"
