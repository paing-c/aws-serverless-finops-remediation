resource "aws_dynamodb_table" "audit_ledger" {
  name         = "${var.project_name}-audit-ledger"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "idempotency_key"

  attribute {
    name = "idempotency_key"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}
