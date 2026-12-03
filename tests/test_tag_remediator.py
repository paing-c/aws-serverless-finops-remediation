import boto3
import pytest
from moto import mock_aws

from src.tag_remediator.handler import PLACEHOLDER, lambda_handler


def _ec2_event(*instance_ids):
    return {
        "source": "aws.ec2",
        "detail-type": "AWS API Call via CloudTrail",
        "detail": {
            "eventName": "RunInstances",
            "eventSource": "ec2.amazonaws.com",
            "eventID": "ec2-create-event",
            "awsRegion": "us-east-1",
            "responseElements": {
                "instancesSet": {
                    "items": [
                        {"instanceId": instance_id} for instance_id in instance_ids
                    ]
                }
            },
        },
    }


def _s3_event(bucket, event_id="s3-create-event"):
    return {
        "source": "aws.s3",
        "detail-type": "AWS API Call via CloudTrail",
        "detail": {
            "eventName": "CreateBucket",
            "eventSource": "s3.amazonaws.com",
            "eventID": event_id,
            "requestParameters": {"bucketName": bucket},
        },
    }


@mock_aws
def test_ec2_tags_each_instance_once_and_preserves_existing_tags(infrastructure):
    ledger, receive = infrastructure()
    ec2 = boto3.client("ec2")
    instances = ec2.run_instances(ImageId="ami-12345678", MinCount=2, MaxCount=2)[
        "Instances"
    ]
    first, second = [instance["InstanceId"] for instance in instances]
    ec2.create_tags(Resources=[first], Tags=[{"Key": "Owner", "Value": "platform"}])
    event = _ec2_event(first, second)

    assert lambda_handler(event, None) == {"remediated": 2, "skipped": 0}
    for resource_id, owner in [(first, "platform"), (second, PLACEHOLDER)]:
        tags = ec2.describe_tags(
            Filters=[{"Name": "resource-id", "Values": [resource_id]}]
        )["Tags"]
        assert {tag["Key"]: tag["Value"] for tag in tags} == {
            "Owner": owner,
            "Environment": PLACEHOLDER,
            "CostCenter": PLACEHOLDER,
            "AutoRemediated": "true",
        }

    # Force a second delivery to hit the ledger even though a tag is missing.
    ec2.delete_tags(Resources=[first], Tags=[{"Key": "CostCenter"}])
    assert lambda_handler(event, None) == {"remediated": 0, "skipped": 2}
    assert len(receive()) == 2
    records = ledger.scan()["Items"]
    assert {record["resource_id"] for record in records} == {first, second}
    assert all(record["status"] == "remediated" for record in records)


@pytest.mark.parametrize("existing", [{}, {"Owner": "finance", "Project": "billing"}])
@mock_aws
def test_s3_adds_missing_tags_and_preserves_the_tag_set(infrastructure, existing):
    ledger, receive = infrastructure()
    s3 = boto3.client("s3")
    bucket = "finops-example-bucket"
    s3.create_bucket(Bucket=bucket)
    if existing:
        s3.put_bucket_tagging(
            Bucket=bucket,
            Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in existing.items()]},
        )

    event = _s3_event(bucket)
    assert lambda_handler(event, None) == {"remediated": 1, "skipped": 0}
    assert lambda_handler(event, None) == {"remediated": 0, "skipped": 1}
    tags = s3.get_bucket_tagging(Bucket=bucket)["TagSet"]
    assert {tag["Key"]: tag["Value"] for tag in tags} == {
        "Owner": PLACEHOLDER,
        "Environment": PLACEHOLDER,
        "CostCenter": PLACEHOLDER,
        "AutoRemediated": "true",
        **existing,
    }
    (alert,) = receive()
    assert alert["resource_id"] == bucket
    assert alert["service"] == "s3"
    assert alert["applied_tags"]["AutoRemediated"] == "true"
    assert ("Owner" in alert["applied_tags"]) == ("Owner" not in existing)
    (record,) = ledger.scan()["Items"]
    assert record["idempotency_key"] == alert["idempotency_key"]
    assert record["status"] == "remediated"


@mock_aws
def test_fully_tagged_bucket_is_skipped(infrastructure):
    ledger, receive = infrastructure()
    s3 = boto3.client("s3")
    bucket = "finops-compliant-bucket"
    s3.create_bucket(Bucket=bucket)
    tags = [
        {"Key": key, "Value": "existing"}
        for key in ("Owner", "CostCenter", "Environment")
    ]
    s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": tags})

    assert lambda_handler(_s3_event(bucket), None) == {"remediated": 0, "skipped": 1}
    assert s3.get_bucket_tagging(Bucket=bucket)["TagSet"] == tags
    assert ledger.scan()["Items"] == []
    assert receive() == []


@mock_aws
def test_new_creation_event_can_remediate_a_recreated_bucket(infrastructure):
    _, receive = infrastructure()
    s3 = boto3.client("s3")
    bucket = "finops-recreated-bucket"
    s3.create_bucket(Bucket=bucket)
    assert lambda_handler(_s3_event(bucket), None)["remediated"] == 1
    # Moto retains bucket tags by name across deletion and recreation.
    s3.delete_bucket_tagging(Bucket=bucket)
    s3.delete_bucket(Bucket=bucket)
    s3.create_bucket(Bucket=bucket)
    assert lambda_handler(_s3_event(bucket, "second-creation"), None)["remediated"] == 1
    assert len(receive()) == 2


@pytest.mark.parametrize(
    "event",
    [
        None,
        {},
        {"detail": None},
        {"detail": {"eventName": "TerminateInstances"}},
        {"detail": {"eventName": "RunInstances"}},
        _ec2_event(),
        _ec2_event("i-12345678", None),
        _s3_event(""),
        {"detail": {"eventName": "CreateBucket", "eventSource": "ec2.amazonaws.com"}},
    ],
)
@mock_aws
def test_malformed_events_raise_for_lambda_dlq(event):
    with pytest.raises(ValueError, match="Malformed or unsupported"):
        lambda_handler(event, None)


@mock_aws
def test_failed_creation_events_are_ignored():
    event = {
        "detail": {"eventName": "RunInstances", "errorCode": "UnauthorizedOperation"}
    }
    assert lambda_handler(event, None) == {"remediated": 0, "skipped": 0}
