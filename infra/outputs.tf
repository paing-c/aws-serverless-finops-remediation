output "ebs_reaper_function_name" {
  value = aws_lambda_function.remediation["ebs-reaper"].function_name
}

output "tag_remediator_function_name" {
  value = aws_lambda_function.remediation["tag-remediator"].function_name
}

output "dynamodb_table_name" {
  value = aws_dynamodb_table.audit_ledger.name
}

output "sns_topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "sqs_dlq_url" {
  value = aws_sqs_queue.dlq.url
}
