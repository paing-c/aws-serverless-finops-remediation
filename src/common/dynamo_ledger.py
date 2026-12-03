"""Conditional claims and audit updates for remediation actions."""

import os
from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import ClientError

AUDIT_RETENTION = timedelta(days=90)


class DynamoLedger:
    def __init__(self):
        self.table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])

    def claim(self, key: str, resource_id: str, action: str) -> bool:
        now = datetime.now(UTC)
        try:
            self.table.put_item(
                Item={
                    "idempotency_key": key,
                    "resource_id": resource_id,
                    "action": action,
                    "status": "in_progress",
                    "timestamp": now.isoformat(),
                    "ttl": int((now + AUDIT_RETENTION).timestamp()),
                },
                ConditionExpression="attribute_not_exists(idempotency_key)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def get(self, key: str) -> dict:
        return self.table.get_item(
            Key={"idempotency_key": key}, ConsistentRead=True
        ).get("Item", {})

    def transition(self, key: str, previous: str, status: str, **details: str) -> bool:
        fields = {
            "status": status,
            "timestamp": datetime.now(UTC).isoformat(),
            **details,
        }
        names = {f"#{field}": field for field in fields}
        values = {f":{field}": value for field, value in fields.items()}
        values[":previous"] = previous
        assignments = ", ".join(f"#{field} = :{field}" for field in fields)
        try:
            self.table.update_item(
                Key={"idempotency_key": key},
                ConditionExpression="#status = :previous",
                UpdateExpression=f"SET {assignments}",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True
