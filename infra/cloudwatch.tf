locals {
  dlq_alarm_name = "${var.project_name}-dlq-visible-messages"
}

resource "aws_cloudwatch_log_group" "lambda" {
  for_each = local.function_names

  name              = "/aws/lambda/${each.value}"
  retention_in_days = 7
}

resource "aws_cloudwatch_metric_alarm" "dlq" {
  alarm_name          = local.dlq_alarm_name
  alarm_description   = "The FinOps remediation dead-letter queue contains a visible message."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]

  dimensions = {
    QueueName = aws_sqs_queue.dlq.name
  }

  depends_on = [aws_sns_topic_policy.alerts]
}
