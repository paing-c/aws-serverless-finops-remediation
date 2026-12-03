"""Scan unattached EBS volumes and delete them after a completed backup."""

import logging
import os
import re

import boto3
from botocore.exceptions import ClientError

from src.common.dynamo_ledger import DynamoLedger
from src.common.notifier import Notifier

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)
ACTION = "delete_ebs_volume"


def _eligible(volume: dict) -> bool:
    return (
        volume["State"] == "available"
        and not volume.get("Attachments")
        and not any(
            tag["Key"] == "DoNotDelete" and tag["Value"].strip().lower() == "true"
            for tag in volume.get("Tags", [])
        )
    )


def _reap(ec2, ledger: DynamoLedger, key: str, volume: dict) -> tuple[str, str]:
    volume_id = volume["VolumeId"]
    if ledger.claim(key, volume_id, ACTION):
        tags = [{"Key": "CreatedBy", "Value": "FinOpsReaper"}]
        if {"Key": "FinOpsTest", "Value": "true"} in volume.get("Tags", []):
            tags.append({"Key": "FinOpsTest", "Value": "true"})
        try:
            snapshot = ec2.create_snapshot(
                VolumeId=volume_id,
                Description=f"FinOps safety backup for {volume_id}",
                TagSpecifications=[
                    {
                        "ResourceType": "snapshot",
                        "Tags": tags,
                    }
                ],
            )
        except Exception as exc:
            ledger.transition(
                key, "in_progress", "failed", error_type=type(exc).__name__
            )
            raise
        snapshot_id = snapshot["SnapshotId"]
        ledger.transition(
            key, "in_progress", "snapshot_pending", snapshot_id=snapshot_id
        )
    else:
        record = ledger.get(key)
        if record.get("status") != "snapshot_pending":
            return "skipped", ""
        snapshot_id = record["snapshot_id"]
        snapshot = ec2.describe_snapshots(SnapshotIds=[snapshot_id])["Snapshots"][0]

    if snapshot["State"] == "error":
        if ledger.transition(
            key, "snapshot_pending", "failed", error_type="SnapshotError"
        ):
            raise RuntimeError(f"Safety snapshot {snapshot_id} failed for {volume_id}")
        return "skipped", ""
    if snapshot["State"] != "completed":
        return "snapshot_pending", snapshot_id

    # Recheck current tags and attachments after the snapshot becomes usable.
    try:
        volume = ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"][0]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "InvalidVolume.NotFound":
            return "skipped", ""
        raise
    if not _eligible(volume):
        return "skipped", ""
    if not ledger.transition(key, "snapshot_pending", "deleting"):
        return "skipped", ""
    try:
        ec2.delete_volume(VolumeId=volume_id)
    except Exception as exc:
        ledger.transition(key, "deleting", "failed", error_type=type(exc).__name__)
        raise
    ledger.transition(key, "deleting", "deleted")
    return "deleted", snapshot_id


def lambda_handler(event: dict, context) -> dict:
    filters = [{"Name": "status", "Values": ["available"]}]
    if isinstance(event, dict) and "test_volume_id" in event:
        test_volume_id = event["test_volume_id"]
        if not isinstance(test_volume_id, str) or not re.fullmatch(
            r"vol-[0-9a-f]{8}(?:[0-9a-f]{9})?", test_volume_id
        ):
            raise ValueError("Invalid test_volume_id")
        filters.extend(
            [
                {"Name": "volume-id", "Values": [test_volume_id]},
                {"Name": "tag:FinOpsTest", "Values": ["true"]},
            ]
        )
    mode = os.getenv("DRY_RUN", "true").strip().lower()
    if mode not in {"true", "false"}:
        raise ValueError("DRY_RUN must be true or false")
    dry_run = mode == "true"
    ec2 = boto3.client("ec2")
    notifier = Notifier()
    ledger = None if dry_run else DynamoLedger()
    counts = {"dry_run": 0, "deleted": 0, "snapshot_pending": 0, "skipped": 0}
    failures = []

    pages = ec2.get_paginator("describe_volumes").paginate(Filters=filters)
    for page in pages:
        for volume in page["Volumes"]:
            if not _eligible(volume):
                counts["skipped"] += 1
                continue
            volume_id = volume["VolumeId"]
            key = f"{ACTION}:{ec2.meta.region_name}:{volume_id}"
            try:
                if dry_run:
                    status = "dry_run"
                    summary = (
                        f"Would snapshot and delete unattached EBS volume {volume_id}."
                    )
                    LOGGER.info(summary)
                    notifier.publish(
                        summary, action=ACTION, status=status, resource_id=volume_id
                    )
                else:
                    status, snapshot_id = _reap(ec2, ledger, key, volume)
                    if status == "deleted":
                        try:
                            notifier.publish(
                                f"Deleted EBS volume {volume_id} after completing "
                                f"snapshot {snapshot_id}.",
                                action=ACTION,
                                status=status,
                                resource_id=volume_id,
                                snapshot_id=snapshot_id,
                                idempotency_key=key,
                            )
                        except Exception as exc:
                            ledger.transition(
                                key,
                                "deleted",
                                "deleted",
                                notification_error_type=type(exc).__name__,
                            )
                            raise
                counts[status] += 1
            except Exception as exc:
                LOGGER.exception("EBS remediation failed for %s", volume_id)
                failures.append(exc)
    if failures:
        raise ExceptionGroup("EBS remediation failed for one or more volumes", failures)
    return counts
