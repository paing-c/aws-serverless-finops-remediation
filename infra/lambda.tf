data "archive_file" "functions" {
  type        = "zip"
  output_path = "${path.module}/finops-functions.zip"

  dynamic "source" {
    for_each = fileset("${path.module}/../src", "**/*.py")

    content {
      filename = "src/${source.value}"
      content  = file("${path.module}/../src/${source.value}")
    }
  }
}

resource "aws_lambda_function" "remediation" {
  for_each = local.functions

  function_name    = local.function_names[each.key]
  role             = aws_iam_role.lambda[each.key].arn
  runtime          = "python3.12"
  handler          = each.value
  filename         = data.archive_file.functions.output_path
  source_code_hash = data.archive_file.functions.output_base64sha256
  timeout          = each.key == "ebs-reaper" ? 300 : 60

  dead_letter_config {
    target_arn = aws_sqs_queue.dlq.arn
  }

  environment {
    variables = {
      TABLE_NAME    = aws_dynamodb_table.audit_ledger.name
      SNS_TOPIC_ARN = aws_sns_topic.alerts.arn
      DRY_RUN       = tostring(var.dry_run)
    }
  }

  depends_on = [aws_iam_role_policy.lambda, aws_cloudwatch_log_group.lambda]
}
