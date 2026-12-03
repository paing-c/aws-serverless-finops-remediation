import json

import boto3
import pytest


@pytest.fixture(autouse=True)
def aws_environment(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("TABLE_NAME", "finops-ledger")
    monkeypatch.delenv("DRY_RUN", raising=False)


@pytest.fixture
def infrastructure(monkeypatch):
    def create():
        ledger = boto3.resource("dynamodb").create_table(
            TableName="finops-ledger",
            KeySchema=[{"AttributeName": "idempotency_key", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "idempotency_key", "AttributeType": "S"}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        sns = boto3.client("sns")
        topic_arn = sns.create_topic(Name="finops-alerts")["TopicArn"]
        monkeypatch.setenv("SNS_TOPIC_ARN", topic_arn)
        sqs = boto3.client("sqs")
        url = sqs.create_queue(QueueName="test-notifications")["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=arn)

        def receive():
            messages = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get(
                "Messages", []
            )
            return [
                json.loads(json.loads(message["Body"])["Message"])
                for message in messages
            ]

        return ledger, receive

    return create
