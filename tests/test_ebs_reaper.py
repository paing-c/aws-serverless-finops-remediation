from datetime import datetime

import boto3
import pytest
from moto import mock_aws

from src.common.dynamo_ledger import DynamoLedger
from src.ebs_reaper.handler import lambda_handler


def _volume_snapshots(ec2, volume_id):
    return ec2.describe_snapshots(
        Filters=[{"Name": "volume-id", "Values": [volume_id]}]
    )["Snapshots"]


@mock_aws
def test_live_test_invocation_only_reaps_the_selected_test_volume(
    infrastructure, monkeypatch
):
    infrastructure()
    monkeypatch.setenv("DRY_RUN", "false")
    ec2 = boto3.client("ec2")
    plain_id = ec2.create_volume(AvailabilityZone="us-east-1a", Size=1)["VolumeId"]
    test_volumes = [
        ec2.create_volume(
            AvailabilityZone="us-east-1a",
            Size=1,
            TagSpecifications=[
                {
                    "ResourceType": "volume",
                    "Tags": [{"Key": "FinOpsTest", "Value": "true"}],
                }
            ],
        )["VolumeId"]
        for _ in range(2)
    ]
    selected_id, other_test_id = test_volumes

    assert lambda_handler({"test_volume_id": plain_id}, None)["deleted"] == 0
    assert lambda_handler({"test_volume_id": selected_id}, None)["deleted"] == 1
    assert {volume["VolumeId"] for volume in ec2.describe_volumes()["Volumes"]} == {
        plain_id,
        other_test_id,
    }
    (snapshot,) = _volume_snapshots(ec2, selected_id)
    assert {"Key": "FinOpsTest", "Value": "true"} in snapshot["Tags"]


@mock_aws
def test_active_mode_deletes_only_available_unprotected_volumes(
    infrastructure, monkeypatch
):
    ledger, receive = infrastructure()
    monkeypatch.setenv("DRY_RUN", "false")
    ec2 = boto3.client("ec2")
    volume_id = ec2.create_volume(AvailabilityZone="us-east-1a", Size=1)["VolumeId"]
    protected_id = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=1,
        TagSpecifications=[
            {
                "ResourceType": "volume",
                "Tags": [{"Key": "DoNotDelete", "Value": "true"}],
            }
        ],
    )["VolumeId"]
    instance_id = ec2.run_instances(
        ImageId="ami-12345678",
        MinCount=1,
        MaxCount=1,
        Placement={"AvailabilityZone": "us-east-1a"},
    )["Instances"][0]["InstanceId"]
    attached_id = ec2.create_volume(AvailabilityZone="us-east-1a", Size=1)["VolumeId"]
    ec2.attach_volume(VolumeId=attached_id, InstanceId=instance_id, Device="/dev/sdf")

    assert lambda_handler({}, None)["deleted"] == 1
    assert lambda_handler({}, None)["deleted"] == 0
    remaining = {volume["VolumeId"] for volume in ec2.describe_volumes()["Volumes"]}
    assert {protected_id, attached_id} <= remaining
    assert volume_id not in remaining
    snapshots = _volume_snapshots(ec2, volume_id)
    assert len(snapshots) == 1
    assert snapshots[0]["VolumeId"] == volume_id
    assert {"Key": "CreatedBy", "Value": "FinOpsReaper"} in snapshots[0]["Tags"]
    alerts = receive()
    assert len(alerts) == 1
    assert alerts[0]["snapshot_id"] == snapshots[0]["SnapshotId"]
    assert alerts[0]["status"] == "deleted"
    (record,) = ledger.scan()["Items"]
    assert record["status"] == "deleted"
    assert record["action"] == "delete_ebs_volume"
    assert record["resource_id"] == volume_id
    assert record["ttl"] > datetime.fromisoformat(record["timestamp"]).timestamp()
    assert not DynamoLedger().claim(
        record["idempotency_key"], volume_id, record["action"]
    )
    assert ledger.scan()["Items"] == [record]


@pytest.mark.parametrize("mode", [None, "true"])
@mock_aws
def test_dry_run_alerts_without_mutating_resources(infrastructure, monkeypatch, mode):
    ledger, receive = infrastructure()
    if mode is not None:
        monkeypatch.setenv("DRY_RUN", mode)
    ec2 = boto3.client("ec2")
    volume_id = ec2.create_volume(AvailabilityZone="us-east-1a", Size=1)["VolumeId"]

    assert lambda_handler({}, None)["dry_run"] == 1
    assert (
        ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"][0]["State"]
        == "available"
    )
    assert _volume_snapshots(ec2, volume_id) == []
    assert ledger.scan()["Items"] == []
    (alert,) = receive()
    assert alert["resource_id"] == volume_id
    assert alert["status"] == "dry_run"
    assert "Would snapshot and delete" in alert["summary"]


@pytest.mark.parametrize("snapshot_state", ["completed", "error"])
@mock_aws
def test_pending_snapshot_is_checked_before_deletion(
    infrastructure, monkeypatch, snapshot_state
):
    ledger, receive = infrastructure()
    monkeypatch.setenv("DRY_RUN", "false")
    ec2 = boto3.client("ec2")
    volume_id = ec2.create_volume(AvailabilityZone="us-east-1a", Size=1)["VolumeId"]
    original_client = boto3.client
    original_create = ec2.create_snapshot
    original_describe = ec2.describe_snapshots

    def create_pending_snapshot(**kwargs):
        return {**original_create(**kwargs), "State": "pending"}

    def client(service, *args, **kwargs):
        return ec2 if service == "ec2" else original_client(service, *args, **kwargs)

    def describe_snapshots(**kwargs):
        result = original_describe(**kwargs)
        for snapshot in result["Snapshots"]:
            snapshot["State"] = snapshot_state
        return result

    monkeypatch.setattr(ec2, "create_snapshot", create_pending_snapshot)
    monkeypatch.setattr(ec2, "describe_snapshots", describe_snapshots)
    monkeypatch.setattr(boto3, "client", client)

    assert lambda_handler({}, None)["snapshot_pending"] == 1
    assert ledger.scan()["Items"][0]["status"] == "snapshot_pending"
    assert receive() == []
    assert ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"]
    if snapshot_state == "completed":
        assert lambda_handler({}, None)["deleted"] == 1
        assert len(receive()) == 1
    else:
        with pytest.raises(ExceptionGroup, match="EBS remediation failed") as error:
            lambda_handler({}, None)
        assert "Safety snapshot" in str(error.value.exceptions[0])
        assert ledger.scan()["Items"][0]["status"] == "failed"
        assert ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"]
        assert lambda_handler({}, None)["skipped"] == 1
        assert receive() == []
    assert len(_volume_snapshots(ec2, volume_id)) == 1


def test_invalid_dry_run_fails_closed(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "typo")
    with pytest.raises(ValueError, match="DRY_RUN"):
        lambda_handler({}, None)
