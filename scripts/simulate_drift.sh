#!/usr/bin/env bash
set -euo pipefail

readonly region=us-east-1
readonly project_name="${PROJECT_NAME:-finops-remediation}"
readonly reaper="${project_name}-ebs-reaper"
readonly ledger="${project_name}-audit-ledger"
export AWS_PAGER=""

usage() {
  cat <<'EOF'
Usage: simulate_drift.sh
       simulate_drift.sh --cleanup BUCKET VOLUME_ID

Uses the current AWS CLI credentials in us-east-1. Set PROJECT_NAME if the
deployed Terraform project uses a non-default name.
EOF
}

aws_cli() {
  aws --region "$region" "$@"
}

test_snapshots() {
  aws_cli ec2 describe-snapshots --owner-ids self --filters \
    "Name=volume-id,Values=$1" \
    "Name=tag:CreatedBy,Values=FinOpsReaper" \
    "Name=tag:FinOpsTest,Values=true" \
    --query 'Snapshots[].SnapshotId' --output text
}

cleanup() {
  local bucket="$1" volume_id="$2" account snapshot_ids snapshot_id result=0
  if [[ ! "$bucket" =~ ^finops-drift-test-[0-9]+$ ||
        ! "$volume_id" =~ ^vol-([0-9a-f]{8}|[0-9a-f]{17})$ ]]; then
    printf 'Cleanup requires the test bucket name and volume ID printed by the script.\n' >&2
    return 2
  fi

  account="$(aws_cli sts get-caller-identity --query Account --output text)"
  snapshot_ids="$(test_snapshots "$volume_id")"
  aws_cli s3api delete-bucket --bucket "$bucket" --expected-bucket-owner "$account" ||
    result=1
  while IFS= read -r snapshot_id; do
    if [[ "$snapshot_id" =~ ^snap-([0-9a-f]{8}|[0-9a-f]{17})$ ]]; then
      printf 'Deleting test snapshot %s\n' "$snapshot_id"
      aws_cli ec2 delete-snapshot --snapshot-id "$snapshot_id" || result=1
    fi
  done <<< "${snapshot_ids//$'\t'/$'\n'}"
  return "$result"
}

invoke_reaper() {
  local volume_id="$1" response="$2" function_error
  function_error="$(aws_cli lambda invoke --function-name "$reaper" \
    --invocation-type RequestResponse --cli-binary-format raw-in-base64-out \
    --cli-read-timeout 310 --payload "{\"test_volume_id\":\"$volume_id\"}" \
    --query FunctionError --output text "$response")"
  cat "$response"
  printf '\n'
  if [[ "$function_error" != "None" ]]; then
    printf 'Lambda reported a function error: %s\n' "$function_error" >&2
    return 1
  fi
}

case "${1:-}" in
  --help|-h)
    usage
    exit 0
    ;;
  --cleanup)
    if [[ "$#" -ne 3 ]]; then
      usage >&2
      exit 2
    fi
    cleanup "$2" "$3"
    exit
    ;;
  '')
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac

response="$(mktemp)"
trap 'rm -f -- "$response"' EXIT

zone="$(aws_cli ec2 describe-availability-zones --filters Name=state,Values=available \
  --query 'AvailabilityZones[?ZoneType==`availability-zone`].ZoneName | sort(@) | [0]' \
  --output text)"
if [[ -z "$zone" || "$zone" == "None" ]]; then
  printf 'No available standard availability zone found in %s.\n' "$region" >&2
  exit 1
fi

bucket="finops-drift-test-$(date +%s)"
volume_id="$(aws_cli ec2 create-volume --availability-zone "$zone" --size 1 \
  --volume-type gp3 --tag-specifications 'ResourceType=volume,Tags=[{Key=FinOpsTest,Value=true}]' \
  --query VolumeId --output text)"
printf 'Test volume: %s\n' "$volume_id"
aws_cli s3api create-bucket --bucket "$bucket"
printf 'Test bucket: %s\nCleanup: %q --cleanup %q %q\n' "$bucket" "$0" "$bucket" "$volume_id"

aws_cli ec2 wait volume-available --volume-ids "$volume_id"
invoke_reaper "$volume_id" "$response"

# A completed snapshot can require a second scan before the reaper deletes the volume.
snapshot_ids="$(test_snapshots "$volume_id")"
while IFS= read -r snapshot_id; do
  if [[ "$snapshot_id" =~ ^snap-([0-9a-f]{8}|[0-9a-f]{17})$ ]]; then
    aws_cli ec2 wait snapshot-completed --snapshot-ids "$snapshot_id"
    invoke_reaper "$volume_id" "$response"
    break
  fi
done <<< "${snapshot_ids//$'\t'/$'\n'}"

printf 'Audit items for the test volume and bucket:\n'
aws_cli dynamodb scan --table-name "$ledger" --consistent-read \
  --filter-expression 'resource_id IN (:volume, :bucket)' \
  --expression-attribute-values "{\":volume\":{\"S\":\"$volume_id\"},\":bucket\":{\"S\":\"$bucket\"}}" \
  --query Items --output json
