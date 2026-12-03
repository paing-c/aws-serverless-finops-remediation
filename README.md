# AWS Serverless FinOps Remediation

An event-driven AWS cost governance project that detects unattached EBS volumes, enforces required tagging on new EC2 instances and S3 buckets, and records remediation decisions for review. The stack is written in Python 3.12 and provisioned with Terraform.

| Business objective | What the automation does |
| --- | --- |
| Reduce idle storage spend | Scans for unattached EBS volumes daily and can remove eligible volumes after a completed safety snapshot. This supports a zero-idle-resource operating goal for EBS in the deployment Region. Retained snapshots still incur storage charges. |
| Improve ownership and cost allocation | Checks new resources for `Owner`, `Environment`, and `CostCenter`. Missing keys receive `unassigned-review-required`, and the resource receives `AutoRemediated=true`. Existing required values are preserved. The placeholders flag work for resource owners to review. |
| Make changes auditable | Records remediation claims and outcomes in DynamoDB, sends SNS alerts, and surfaces failed asynchronous invocations through SQS and CloudWatch. |

## Architecture

```mermaid
flowchart LR
    Schedule["EventBridge schedule<br/>rate(1 day)"] --> Reaper["Lambda<br/>ebs-reaper"]
    Trail["CloudTrail write events<br/>RunInstances / CreateBucket"] --> Rule["EventBridge event rule"]
    Rule --> Remediator["Lambda<br/>tag-remediator"]

    Reaper -->|Snapshot then delete| EBS["Unattached EBS volumes"]
    Remediator -->|Fill missing tags| Resources["EC2 instances and S3 buckets"]

    Reaper --> Ledger["DynamoDB idempotency and audit ledger<br/>finops-remediation-audit-ledger"]
    Remediator --> Ledger
    Reaper -->|Async invocation failure| DLQ["SQS dead-letter queue<br/>finops-remediation-dlq"]
    Remediator -->|Async invocation failure| DLQ
    DLQ -->|Visible messages > 0| Alarm["CloudWatch alarm"]
    Alarm --> SNS["SNS<br/>finops-remediation-alerts"]
    Reaper -->|Remediation or dry-run alert| SNS
    Remediator -->|Remediation alert| SNS
    SNS --> Email["Confirmed email subscription"]
```

Terraform manages the functions, EventBridge rules, IAM roles, audit table, notifications, queue, alarm, and seven-day Lambda log groups. Automatic tag remediation requires an existing, actively logging CloudTrail trail that captures write management events in `us-east-1`. [AWS CloudTrail event delivery](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-service-event-cloudtrail.html)

## Security and resilience

- **Least-privilege IAM.** Each function has a separate role and inline policy. DynamoDB, SNS, and SQS permissions use exact resource ARNs. The tag remediator's EC2 writes are limited to the approved tag keys, and its S3 tag permissions are limited to buckets owned by the deployment account.
- **Conditional idempotency and audit.** DynamoDB claims use `attribute_not_exists(idempotency_key)` before mutations. Subsequent state transitions are also conditional. The on-demand table stores the resource ID, action, status, timestamp, and a 90-day TTL, plus snapshot IDs or error metadata where applicable. A duplicate event cannot reclaim the same key while the record exists.
- **Snapshot-first deletion.** The reaper skips volumes marked `DoNotDelete=true`. In active mode it creates a snapshot tagged `CreatedBy=FinOpsReaper`, waits for it to complete across invocations as needed, and rechecks the volume's attachment status and exemption before deletion. Dry-run mode logs and sends an alert without creating a snapshot, deleting a volume, or claiming a ledger entry.
- **Retries and DLQ redrive.** The tag-remediation EventBridge target allows two delivery retries and a maximum event age of 3,600 seconds. Both Lambda functions send exhausted asynchronous invocations to the shared SQS DLQ, which retains messages for 14 days. A CloudWatch alarm publishes to SNS when a message is visible. For manual redrive, inspect the message and function logs, fix the cause, and check the ledger before replaying the message body to the original Lambda. Delete the DLQ message after verifying the outcome. A retained failed claim can block replay, so reconcile AWS resource state before any operator-approved reset. A synchronous invocation returns errors to the caller. [AWS Lambda dead-letter queues](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-retain-records.html)

## Local testing

Use Python 3.12. These commands use Bash from the repository root. On PowerShell, activate the environment with `.\.venv\Scripts\Activate.ps1`.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
ruff check src tests
pytest -v
```

The current suite collects 22 pytest cases using Moto to mock AWS. It covers duplicate events, preservation of existing tags, dry-run and active deletion, snapshot failure, scoped test invocations, and malformed payloads. Screenshot 01 captures an earlier 21-test run. GitHub Actions runs the Python checks and Terraform formatting and validation on pushes and pull requests targeting `main`.

## Deploy to us-east-1

Use Terraform 1.6 or later, AWS CLI v2, and credentials for a sandbox account. The helper uses Bash and targets `us-east-1`. Start in dry-run mode because the scheduled reaper in active mode can process **any eligible unattached volume in the Region**. The Terraform default for `dry_run` is `false`.

```bash
git clone https://github.com/paing-c/aws-serverless-finops-remediation.git
cd aws-serverless-finops-remediation

aws sts get-caller-identity --region us-east-1
read -rp 'SNS alert email: ' TF_VAR_alert_email
export TF_VAR_alert_email
export TF_VAR_dry_run=true

terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply
terraform -chdir=infra output
```

Confirm the SNS subscription from your inbox. Keep the Terraform state private because it can include the subscription email. In a sandbox where every eligible unattached volume can be reaped, switch to active mode for the full EBS verification.

```bash
export TF_VAR_dry_run=false
terraform -chdir=infra plan
terraform -chdir=infra apply
```

| Terraform output | Value |
| --- | --- |
| `ebs_reaper_function_name` | Deployed EBS reaper Lambda name |
| `tag_remediator_function_name` | Deployed tag remediator Lambda name |
| `dynamodb_table_name` | Audit ledger table name |
| `sns_topic_arn` | Remediation and alarm topic ARN |
| `sqs_dlq_url` | Shared dead-letter queue URL |

## Live verification

### 1. Exercise the EBS reaper

```bash
./scripts/simulate_drift.sh
```

The script creates an unattached 1 GiB `gp3` volume tagged `FinOpsTest=true` and an empty bucket named `finops-drift-test-<timestamp>`. It invokes the reaper synchronously with the test volume ID, checks for the tagged safety snapshot, and invokes the reaper again after the snapshot completes when applicable. It prints matching audit records and the cleanup command. In active mode, look for a `deleted` audit record with a snapshot ID. In dry-run mode, look for a `dry_run` count and an SNS email. The bucket's audit record can appear later because the CloudTrail path is asynchronous.

### 2. Invoke the tag remediator with a CloudTrail-shaped event

Use the test bucket printed by the helper. This synchronous call exercises the Lambda handler directly. To verify EventBridge delivery separately, observe the tags and ledger after creating a test bucket and before invoking the handler manually.

```bash
read -rp 'Test bucket from simulate_drift.sh: ' TEST_BUCKET
ACCOUNT_ID="$(aws sts get-caller-identity --region us-east-1 --query Account --output text)"
TAG_REMEDIATOR="$(terraform -chdir=infra output -raw tag_remediator_function_name)"
EVENT_ID="finops-readme-$(date +%s)"
WORK_DIR="$(mktemp -d)"

cat > "$WORK_DIR/create-bucket-event.json" <<EOF
{
  "source": "aws.s3",
  "detail-type": "AWS API Call via CloudTrail",
  "region": "us-east-1",
  "detail": {
    "eventSource": "s3.amazonaws.com",
    "eventName": "CreateBucket",
    "eventID": "$EVENT_ID",
    "awsRegion": "us-east-1",
    "recipientAccountId": "$ACCOUNT_ID",
    "requestParameters": {"bucketName": "$TEST_BUCKET"}
  }
}
EOF

aws lambda invoke --region us-east-1 \
  --function-name "$TAG_REMEDIATOR" --invocation-type RequestResponse \
  --cli-binary-format raw-in-base64-out \
  --payload "file://$WORK_DIR/create-bucket-event.json" "$WORK_DIR/response.json"
cat "$WORK_DIR/response.json"

aws s3api get-bucket-tagging --region us-east-1 \
  --bucket "$TEST_BUCKET" --expected-bucket-owner "$ACCOUNT_ID"

rm -f -- "$WORK_DIR/create-bucket-event.json" "$WORK_DIR/response.json"
rmdir -- "$WORK_DIR"
```

Check that the invocation metadata has no `FunctionError`. A bucket with missing tags should return `{"remediated": 1, "skipped": 0}`. If EventBridge already remediated it, a skip is expected. Verify the three required keys and `AutoRemediated=true` in the tag set. The `RunInstances` path reads IDs from `detail.responseElements.instancesSet.items` and is covered by the Moto tests.

## Cost-safe teardown

Remove the live test resources before destroying the stack. Use the exact bucket and volume IDs printed by the helper.

```bash
read -rp 'Test bucket from simulate_drift.sh: ' TEST_BUCKET
read -rp 'Test volume ID from simulate_drift.sh: ' TEST_VOLUME_ID
./scripts/simulate_drift.sh --cleanup "$TEST_BUCKET" "$TEST_VOLUME_ID"

aws ec2 describe-volumes --region us-east-1 \
  --filters "Name=volume-id,Values=$TEST_VOLUME_ID" "Name=tag:FinOpsTest,Values=true" \
  --query 'Volumes[].{ID:VolumeId,State:State,Tags:Tags}'
```

The cleanup flag deletes the empty test bucket and snapshots matching the supplied volume ID and both test tags. If the volume check still shows the exact test volume in the `available` state, delete it explicitly. This can happen after a dry run or an interrupted test.

```bash
aws ec2 delete-volume --region us-east-1 --volume-id "$TEST_VOLUME_ID"
```

Destroy the Terraform-managed stack with the same credentials, state, and variable values used for deployment. Review any other retained snapshots created by the scheduled reaper separately. Terraform tracks the stack resources, while Lambda-created snapshots and CLI-created test resources have their own lifecycle.

```bash
terraform -chdir=infra destroy
unset TF_VAR_alert_email TF_VAR_dry_run
```

## Verification screenshots

### 1. Local tests

![Terminal showing 21 passing pytest and Moto cases](docs/screenshots/01-pytest-moto-pass.jpg)

The captured local run passed 21 cases. The current suite includes an additional test for scoped EBS invocation.

### 2. Terraform validation

![Terraform initialization and successful validation](docs/screenshots/02-terraform-validate.png)

Terraform initializes the providers and validates the stack configuration.

### 3. Terraform apply and outputs

![Terraform apply and named stack outputs](docs/screenshots/03-terraform-apply-outputs.png)

The apply output lists both Lambda names, the table name, the SNS topic ARN, and the DLQ URL.

### 4. Live EBS simulation

![Drift simulation showing a deleted volume and DynamoDB audit record](docs/screenshots/04-live-ebs-reaper-simulation.png)

The helper records a snapshot ID and a `deleted` result for the test volume.

### 5. Direct S3 remediation

![Synchronous Lambda invocation reporting one S3 bucket remediated](docs/screenshots/05-live-s3-tag-remediator.png)

A direct invocation with a CloudTrail-shaped `CreateBucket` payload remediates one bucket.

### 6. EventBridge rule

![EventBridge console showing the enabled tag-remediation rule](docs/screenshots/06-eventbridge-rules.png)

The EventBridge console shows the tag-remediation event rule enabled on the default bus.

### 7. S3 tags after remediation

![S3 console showing the three required tags and AutoRemediated marker](docs/screenshots/07-s3-auto-tagged.png)

The test bucket has the three required placeholder values and `AutoRemediated=true`.

### 8. DynamoDB audit ledger

![DynamoDB console showing EBS and S3 audit records](docs/screenshots/08-dynamodb-audit-ledger.png)

The ledger contains the EBS deletion and tag-remediation outcomes.

### 9. SNS email alerts

![Email notifications for EBS deletion and S3 tag remediation](docs/screenshots/09-sns-email-alerts.png)

The confirmed subscriber received separate alerts for the volume deletion and the missing tags.

### 10. Terraform teardown

![Terraform destroy completing successfully](docs/screenshots/10-terraform-destroy.png)

The captured teardown shows Terraform removing the managed stack.
