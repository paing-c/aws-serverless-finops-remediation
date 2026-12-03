terraform {
  required_version = ">= 1.6"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.0"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project   = var.project_name
      ManagedBy = "Terraform"
    }
  }
}

data "aws_partition" "current" {}
data "aws_caller_identity" "current" {}

locals {
  functions = {
    ebs-reaper     = "src.ebs_reaper.handler.lambda_handler"
    tag-remediator = "src.tag_remediator.handler.lambda_handler"
  }

  function_names = {
    for key in keys(local.functions) : key => "${var.project_name}-${key}"
  }

  partition  = data.aws_partition.current.partition
  account_id = data.aws_caller_identity.current.account_id
  ec2_arn    = "arn:${local.partition}:ec2:${var.aws_region}"
}
