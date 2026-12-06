#!/usr/bin/env bash
# GARIM 배포 선행 자원 (14주차, #36 "지금 바로"). 시간당 요금이 붙지 않는 것만 만듭니다.
#
#   보안 그룹 2개   garim-alb-sg  : HTTP 80, .env ALLOWED_CIDRS(팀원·교수님·발표장 /32)에서만
#                   garim-task-sg : 8000, garim-alb-sg에서 오는 것만 (Task 직접 접속 차단)
#   게이트웨이 엔드포인트 S3·DynamoDB (무료, 기본 VPC 라우팅 테이블)
#   ECS 클러스터    garim (FARGATE·FARGATE_SPOT, Container Insights 끔)
#   API 키          SSM Parameter Store SecureString /garim/api-key (없을 때만 새로 만듦, 값은 출력 안 함)
#
# 사용: AWS_PROFILE=garim scripts/aws-deploy-base.sh
#   - 결정 사항은 #32 (HTTP + IP 제한, 기본 VPC 퍼블릭 서브넷, NAT 없음)
#   - ALB·대상 그룹·Task Definition·Service는 이미지가 나온 뒤 만듭니다 (ALB는 시간당 요금)
#   - 허용 IP를 바꾸려면 .env의 ALLOWED_CIDRS를 고치고 다시 실행 (기존 규칙을 지우고 다시 넣음)
#   - 모든 자원에 Project=garim 태그 (#20 정리용)
set -euo pipefail
cd "$(dirname "$0")/.."

# .env에서는 이 스크립트가 쓰는 값만 읽는다(#42 리뷰). 통째로 source하면 .env의 MAX_QUEUE·AWS_PROFILE 등이
# 명령줄 값을 덮어쓴다. 명령줄 환경 변수가 있으면 그게 우선
env_get() {
  [ -f .env ] || return 0
  LC_ALL=C sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" .env | tail -1 | tr -d '\r' \
    | LC_ALL=C sed -E "s/^[[:space:]]*['\"]?//; s/['\"]?[[:space:]]*$//"
}
ALLOWED_CIDRS="${ALLOWED_CIDRS:-$(env_get ALLOWED_CIDRS)}"
: "${ALLOWED_CIDRS:?.env에 ALLOWED_CIDRS를 넣으세요 (쉼표로 구분한 x.x.x.x/32 목록)}"
REGION="${AWS_REGION:-ap-northeast-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
CLUSTER=garim
ALB_SG_NAME=garim-alb-sg
TASK_SG_NAME=garim-task-sg
APP_PORT=8000
API_KEY_PARAM=/garim/api-key

say() { printf '\n== %s\n' "$*"; }

say "계정 확인"
aws sts get-caller-identity --query Arn --output text | sed -E 's/[0-9]{12}/<account>/'

VPC=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)
[ "$VPC" != "None" ] || { echo "기본 VPC가 없습니다"; exit 1; }
say "기본 VPC: $VPC"
aws ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" "Name=default-for-az,Values=true" \
  --query 'Subnets[].[AvailabilityZone,SubnetId,MapPublicIpOnLaunch]' --output text | sort

sg_id() {
  aws ec2 describe-security-groups --filters "Name=vpc-id,Values=$VPC" "Name=group-name,Values=$1" \
    --query 'SecurityGroups[0].GroupId' --output text
}
ensure_sg() {
  local name=$1 desc=$2 id
  id=$(sg_id "$name")
  if [ "$id" = "None" ]; then
    id=$(aws ec2 create-security-group --group-name "$name" --description "$desc" --vpc-id "$VPC" \
      --tag-specifications "ResourceType=security-group,Tags=[{Key=Project,Value=garim},{Key=Name,Value=$name}]" \
      --query GroupId --output text)
    echo "생성: $name $id" >&2
  else
    echo "이미 있음: $name $id" >&2
  fi
  echo "$id"
}
clear_ingress() {
  local ids
  ids=$(aws ec2 describe-security-group-rules --filters "Name=group-id,Values=$1" \
    --query 'SecurityGroupRules[?!IsEgress].SecurityGroupRuleId' --output text)
  if [ -n "$ids" ] && [ "$ids" != "None" ]; then
    # shellcheck disable=SC2086
    aws ec2 revoke-security-group-ingress --group-id "$1" --security-group-rule-ids $ids >/dev/null
  fi
}

say "보안 그룹"
ALB_SG=$(ensure_sg "$ALB_SG_NAME" "GARIM ALB - HTTP 80 from allowed IPs only")
TASK_SG=$(ensure_sg "$TASK_SG_NAME" "GARIM ECS tasks - port 8000 from ALB SG only")

# 규칙을 지우기 전에 전부 검사한다(잘못된 값으로 지우기만 하고 멈추면 아무도 접속 못 함)
IFS=',' read -r -a RAW <<< "$ALLOWED_CIDRS"
CIDRS=()
for cidr in "${RAW[@]}"; do
  cidr=$(echo "$cidr" | tr -d '[:space:]')
  [ -n "$cidr" ] || continue
  if ! [[ "$cidr" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})/32$ ]] \
     || (( BASH_REMATCH[1] > 255 || BASH_REMATCH[2] > 255 || BASH_REMATCH[3] > 255 || BASH_REMATCH[4] > 255 )); then
    echo "ALLOWED_CIDRS에 잘못된 값이 있어 아무것도 바꾸지 않았습니다 (x.x.x.x/32 형식만): ${cidr:0:40}"; exit 1
  fi
  CIDRS+=("$cidr")
done
[ "${#CIDRS[@]}" -gt 0 ] || { echo "ALLOWED_CIDRS가 비어 있습니다"; exit 1; }

clear_ingress "$ALB_SG"
for cidr in "${CIDRS[@]}"; do
  aws ec2 authorize-security-group-ingress --group-id "$ALB_SG" \
    --ip-permissions "IpProtocol=tcp,FromPort=80,ToPort=80,IpRanges=[{CidrIp=$cidr,Description=garim-allowed}]" >/dev/null
done
echo "$ALB_SG_NAME: HTTP 80 허용 ${#CIDRS[@]}개 (/32)"

clear_ingress "$TASK_SG"
aws ec2 authorize-security-group-ingress --group-id "$TASK_SG" \
  --ip-permissions "IpProtocol=tcp,FromPort=$APP_PORT,ToPort=$APP_PORT,UserIdGroupPairs=[{GroupId=$ALB_SG,Description=from-garim-alb}]" >/dev/null
echo "$TASK_SG_NAME: $APP_PORT ← $ALB_SG_NAME 만"

say "게이트웨이 엔드포인트 (S3·DynamoDB, 무료)"
RTBS=$(aws ec2 describe-route-tables --filters "Name=vpc-id,Values=$VPC" --query 'RouteTables[].RouteTableId' --output text)
for svc in s3 dynamodb; do
  name="com.amazonaws.$REGION.$svc"
  ep=$(aws ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$VPC" "Name=service-name,Values=$name" \
    "Name=vpc-endpoint-type,Values=Gateway" --query 'VpcEndpoints[0].VpcEndpointId' --output text)
  if [ "$ep" = "None" ]; then
    # shellcheck disable=SC2086
    ep=$(aws ec2 create-vpc-endpoint --vpc-id "$VPC" --vpc-endpoint-type Gateway --service-name "$name" \
      --route-table-ids $RTBS \
      --tag-specifications "ResourceType=vpc-endpoint,Tags=[{Key=Project,Value=garim},{Key=Name,Value=garim-$svc}]" \
      --query 'VpcEndpoint.VpcEndpointId' --output text)
    echo "생성: $svc $ep"
  else
    echo "이미 있음: $svc $ep"
  fi
done

say "ECS 클러스터: $CLUSTER"
status=$(aws ecs describe-clusters --clusters "$CLUSTER" --query 'clusters[0].status' --output text 2>/dev/null || true)
if [ "$status" = "ACTIVE" ]; then
  echo "이미 있음"
else
  aws ecs create-cluster --cluster-name "$CLUSTER" \
    --capacity-providers FARGATE FARGATE_SPOT \
    --default-capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
    --settings name=containerInsights,value=disabled \
    --tags key=Project,value=garim >/dev/null
  echo "생성 (FARGATE·FARGATE_SPOT, Container Insights 끔)"
fi

say "API 키: SSM $API_KEY_PARAM"
if aws ssm describe-parameters --parameter-filters "Key=Name,Values=$API_KEY_PARAM" \
     --query 'length(Parameters)' --output text | grep -qx 1; then
  echo "이미 있음 (값은 바꾸지 않음)"
else
  # ASCII 키(#30: ASCII가 아니면 서버가 안 뜸). 값은 화면·로그에 내보내지 않는다
  key=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
  aws ssm put-parameter --name "$API_KEY_PARAM" --type SecureString --value "$key" \
    --description "GARIM X-API-Key (ECS secrets). Do not print." \
    --tags Key=Project,Value=garim >/dev/null
  unset key
  echo "생성 (SecureString, 기본 aws/ssm 키)"
fi

say "완료"
echo "ALB SG  : $ALB_SG"
echo "Task SG : $TASK_SG"
echo "키 값 확인(팀원 전달용, 본인 터미널에서만):"
echo "  aws ssm get-parameter --name $API_KEY_PARAM --with-decryption --query Parameter.Value --output text"
