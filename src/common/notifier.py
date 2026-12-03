"""Publish remediation details for people and downstream consumers."""

import json
import os

import boto3


class Notifier:
    def __init__(self):
        self.topic_arn = os.environ["SNS_TOPIC_ARN"]
        self.client = boto3.client("sns", region_name=self.topic_arn.split(":")[3])

    def publish(self, summary: str, **details: object) -> None:
        payload = json.dumps({"summary": summary, **details})
        self.client.publish(
            TopicArn=self.topic_arn,
            Subject="FinOps remediation",
            MessageStructure="json",
            Message=json.dumps(
                {
                    "default": payload,
                    "email": summary,
                    "email-json": payload,
                }
            ),
        )
