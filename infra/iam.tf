data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

locals {
  volume_arn   = "${local.ec2_arn}:${local.account_id}:volume/*"
  snapshot_arn = "${local.ec2_arn}::snapshot/*"

  ebs_permissions = [
    {
      Action   = ["ec2:DescribeVolumes", "ec2:DescribeSnapshots"]
      Resource = "*"
    },
    {
      Action   = ["ec2:CreateSnapshot", "ec2:DeleteVolume"]
      Resource = local.volume_arn
      Condition = {
        StringNotEqualsIgnoreCase = { "ec2:ResourceTag/DoNotDelete" = "true" }
      }
    },
    {
      Action   = ["ec2:CreateSnapshot"]
      Resource = local.snapshot_arn
      Condition = {
        StringEquals = { "aws:RequestTag/CreatedBy" = "FinOpsReaper" }
      }
    },
    {
      Action   = ["ec2:CreateTags"]
      Resource = local.snapshot_arn
      Condition = {
        StringEquals = {
          "ec2:CreateAction"         = "CreateSnapshot"
          "aws:RequestTag/CreatedBy" = "FinOpsReaper"
        }
      }
    }
  ]

  tag_permissions = [
    {
      Action   = ["ec2:DescribeInstances", "ec2:DescribeTags"]
      Resource = "*"
    },
    {
      Action   = ["ec2:CreateTags"]
      Resource = "${local.ec2_arn}:${local.account_id}:instance/*"
      Condition = {
        "ForAllValues:StringEquals" = {
          "aws:TagKeys" = ["Owner", "Environment", "CostCenter", "AutoRemediated"]
        }
        StringEquals = { "aws:RequestTag/AutoRemediated" = "true" }
      }
    },
    {
      Action   = ["s3:GetBucketTagging", "s3:PutBucketTagging"]
      Resource = "arn:${local.partition}:s3:::*"
      Condition = {
        StringEquals = { "aws:ResourceAccount" = local.account_id }
      }
    }
  ]

  service_permissions = {
    ebs-reaper     = local.ebs_permissions
    tag-remediator = local.tag_permissions
  }
}

resource "aws_iam_role" "lambda" {
  for_each = local.functions

  name               = local.function_names[each.key]
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy" "lambda" {
  for_each = local.functions

  name = "remediation"
  role = aws_iam_role.lambda[each.key].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Effect   = "Allow"
          Action   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"]
          Resource = aws_dynamodb_table.audit_ledger.arn
        },
        {
          Effect   = "Allow"
          Action   = "sns:Publish"
          Resource = aws_sns_topic.alerts.arn
        },
        {
          Effect   = "Allow"
          Action   = "sqs:SendMessage"
          Resource = aws_sqs_queue.dlq.arn
        },
        {
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "${aws_cloudwatch_log_group.lambda[each.key].arn}:log-stream:*"
        }
      ],
      [
        for permission in local.service_permissions[each.key] : merge({ Effect = "Allow" }, permission)
      ]
    )
  })
}
