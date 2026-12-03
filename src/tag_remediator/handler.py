"""Apply missing cost allocation tags to resources created through AWS APIs."""

import logging
import re

import boto3
from botocore.exceptions import ClientError

from src.common.dynamo_ledger import DynamoLedger
from src.common.notifier import Notifier

LOGGER = logging.getLogger(__name__)
REQUIRED_TAGS = ("Owner", "Environment", "CostCenter")
PLACEHOLDER = "unassigned-review-required"
ACTION = "apply_required_tags"
EVENT_SOURCES = {"RunInstances": "ec2", "CreateBucket": "s3"}


def _parse_event(event: dict) -> tuple[dict, str, list[str]]:
    try:
        detail = event["detail"]
        service = EVENT_SOURCES[detail["eventName"]]
        source = detail.get("eventSource", f"{service}.amazonaws.com")
        if source != f"{service}.amazonaws.com":
            raise ValueError("CloudTrail event source does not match the API")
        if detail.get("errorCode"):
            return detail, service, []
        if service == "ec2":
            items = detail["responseElements"]["instancesSet"]["items"]
            if not isinstance(items, list) or not items:
                raise ValueError("RunInstances must contain at least one instance")
            resources = [item["instanceId"] for item in items]
            pattern = r"i-[0-9a-f]{8}(?:[0-9a-f]{9})?"
        else:
            resources = [detail["requestParameters"]["bucketName"]]
            pattern = r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
        if any(not re.fullmatch(pattern, resource) for resource in resources):
            raise ValueError("Invalid resource identifier")
        for field in ("eventID", "awsRegion", "recipientAccountId"):
            if field in detail and (
                not isinstance(detail[field], str) or not detail[field].strip()
            ):
                raise ValueError(f"Invalid CloudTrail {field}")
        return detail, service, list(dict.fromkeys(resources))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Malformed or unsupported CloudTrail creation event") from exc


def _get_tags(client, service: str, resource_id: str, owner: dict) -> dict[str, str]:
    if service == "ec2":
        pages = client.get_paginator("describe_tags").paginate(
            Filters=[{"Name": "resource-id", "Values": [resource_id]}]
        )
        return {tag["Key"]: tag["Value"] for page in pages for tag in page["Tags"]}
    try:
        response = client.get_bucket_tagging(Bucket=resource_id, **owner)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchTagSet":
            return {}
        raise
    return {tag["Key"]: tag["Value"] for tag in response["TagSet"]}


def _apply_tags(client, service: str, resource_id: str, tags: dict, owner: dict):
    tag_set = [{"Key": key, "Value": value} for key, value in tags.items()]
    if service == "ec2":
        client.create_tags(Resources=[resource_id], Tags=tag_set)
    else:
        client.put_bucket_tagging(
            Bucket=resource_id, Tagging={"TagSet": tag_set}, **owner
        )


def lambda_handler(event: dict, context) -> dict:
    detail, service, resources = _parse_event(event)
    counts = {"remediated": 0, "skipped": 0}
    if not resources:
        return counts

    client = boto3.client(service, region_name=detail.get("awsRegion"))
    account = detail.get("recipientAccountId")
    owner = {"ExpectedBucketOwner": account} if service == "s3" and account else {}
    event_id = detail.get("eventID", "")
    ledger = DynamoLedger()
    notifier = Notifier()
    failures = []

    for resource_id in resources:
        scope = client.meta.region_name if service == "ec2" else "global"
        key = f"{ACTION}:{service}:{account or ''}:{scope}:{resource_id}:{event_id}"
        try:
            existing = _get_tags(client, service, resource_id, owner)
            missing = [name for name in REQUIRED_TAGS if name not in existing]
            if not missing or not ledger.claim(key, resource_id, ACTION):
                counts["skipped"] += 1
                continue
            applied = dict.fromkeys(missing, PLACEHOLDER)
            applied["AutoRemediated"] = "true"
            try:
                tags = applied if service == "ec2" else {**existing, **applied}
                _apply_tags(client, service, resource_id, tags, owner)
            except Exception as exc:
                ledger.transition(
                    key, "in_progress", "failed", error_type=type(exc).__name__
                )
                raise
            ledger.transition(key, "in_progress", "remediated")
            try:
                notifier.publish(
                    f"Applied missing tags to {service.upper()} resource {resource_id}: "
                    f"{', '.join(missing)}.",
                    action=ACTION,
                    status="remediated",
                    resource_id=resource_id,
                    service=service,
                    applied_tags=applied,
                    idempotency_key=key,
                )
            except Exception as exc:
                ledger.transition(
                    key,
                    "remediated",
                    "remediated",
                    notification_error_type=type(exc).__name__,
                )
                raise
            counts["remediated"] += 1
        except Exception as exc:
            LOGGER.exception("Tag remediation failed for %s", resource_id)
            failures.append(exc)
    if failures:
        raise ExceptionGroup(
            "Tag remediation failed for one or more resources", failures
        )
    return counts
