resource "aws_cloudwatch_event_rule" "ebs_reaper" {
  name                = local.function_names["ebs-reaper"]
  schedule_expression = "rate(1 day)"
}

resource "aws_cloudwatch_event_rule" "tag_remediator" {
  name = local.function_names["tag-remediator"]
  event_pattern = jsonencode({
    "detail-type" = ["AWS API Call via CloudTrail"]
    "$or" = [
      {
        source = ["aws.ec2"]
        detail = {
          eventSource = ["ec2.amazonaws.com"]
          eventName   = ["RunInstances"]
        }
      },
      {
        source = ["aws.s3"]
        detail = {
          eventSource = ["s3.amazonaws.com"]
          eventName   = ["CreateBucket"]
        }
      }
    ]
  })
}

locals {
  rule_names = {
    ebs-reaper     = aws_cloudwatch_event_rule.ebs_reaper.name
    tag-remediator = aws_cloudwatch_event_rule.tag_remediator.name
  }

  rule_arns = {
    ebs-reaper     = aws_cloudwatch_event_rule.ebs_reaper.arn
    tag-remediator = aws_cloudwatch_event_rule.tag_remediator.arn
  }
}

resource "aws_lambda_permission" "eventbridge" {
  for_each = local.functions

  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.remediation[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = local.rule_arns[each.key]
}

resource "aws_cloudwatch_event_target" "lambda" {
  for_each = local.functions

  rule      = local.rule_names[each.key]
  target_id = each.key
  arn       = aws_lambda_function.remediation[each.key].arn

  dynamic "retry_policy" {
    for_each = each.key == "tag-remediator" ? [2] : []

    content {
      maximum_retry_attempts       = retry_policy.value
      maximum_event_age_in_seconds = 3600
    }
  }

  depends_on = [aws_lambda_permission.eventbridge]
}
