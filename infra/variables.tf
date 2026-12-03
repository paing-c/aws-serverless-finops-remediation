variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "project_name" {
  type    = string
  default = "finops-remediation"

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9_-]{0,44}$", var.project_name))
    error_message = "The project name must be 1 to 45 letters, numbers, underscores or hyphens and start with a letter or number."
  }
}

variable "dry_run" {
  type    = bool
  default = false
}

variable "alert_email" {
  type      = string
  sensitive = true
}
